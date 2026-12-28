import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { Types } from 'mongoose'
import { FakeAIBackend, InMemoryChatStore, RecordedCall } from '../../../controller/chat-test-harness'
import { labelContentHash } from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/label'
import { configureVisibility, includableRows, resetVisibility } from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { getConversationRepository } from '../../../../../../src/libs/repositories/conversation'
import { historyForModel, viewerOf } from '../../../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { historyForSender } from '../../../../../../src/modules/enterprise_search/utils/follow-up-turn'
import { accessCheckBreakers } from '../../../../../../src/modules/enterprise_search/utils/access-check-breaker'
import { registerUpstreams } from '../../../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../../../src/modules/tokens_manager/config/config'
import { answersWithoutLabels } from '../../../helpers/unlabelled-store'

/**
 * A service agent reads its own knowledge as itself, and every question in its chat carries that knowledge in its
 * filters (`appliedFilters`), which the asker may not be able to open. The history filter (`historyForModel`) empties
 * such an answer; the reader check (`includableRows`, given the rows from before the filter as `unfiltered`) puts it
 * back by its label only when those filters alone emptied it. A source the answer itself names (a citation its label
 * does not), or a file on its question, that the asker can't open keeps it emptied.
 */

const ORG = new Types.ObjectId().toHexString()
const ASKER = new Types.ObjectId().toHexString()
const SVC = 'svc-agent'
const KNOWLEDGE = 'app-knowledge'
const CITED = 'rec-cited'
const FILE = 'rec-asker-file'
const NAMED = 'rec-named'
const appConfig = { aiBackend: 'http://ai.test', iamBackend: 'http://iam.test', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' } as never

const AGENT_FILTERS = { apps: [{ id: KNOWLEDGE, name: 'Knowledge', nodeType: 'app' }], kb: [], recordGroups: [], records: [], recordsExact: [] }
const CARD = 'I need your approval to create the issue.'
const CARD_PARTS = [
  { type: 'text', content: CARD },
  { type: 'tool_call', toolCallId: 'call-create', toolName: 'tracker__create_issue', status: 'awaiting_approval', approval: { approvalId: 'appr-1', toolName: 'create_issue', kind: 'write', arguments: { summary: 'An issue' } } },
]

/** The asker's question and the service agent's answer that holds a card; its label names the agent and no record. */
const chat = (opts: { fileOnQuestion?: boolean; named?: boolean; namedBeforeTheFlag?: boolean } = {}) => {
  const store = new InMemoryChatStore()
  store.install()
  const ai = new FakeAIBackend()
  ai.install()
  const session = store.addSession({ orgId: ORG, userId: ASKER, initiator: ASKER, sessionType: 'agent', agentKey: SVC, isShared: false, sharedWith: [], aclVersion: 0 })
  const asked = store.addMessage(session, {
    messageType: 'user_query',
    content: 'create the issue',
    authorUserId: ASKER,
    // A record named with @ joins the agent's knowledge in the question's filters, marked as the asker's.
    appliedFilters: opts.named
      ? { ...AGENT_FILTERS, records: [{ id: NAMED, name: 'Named', nodeType: 'record', mentioned: true }] }
      : // A question saved before `mentioned` was stored: no node says either way, and its records are the ones named.
        opts.namedBeforeTheFlag
        ? { ...AGENT_FILTERS, records: [{ id: NAMED, name: 'Named', nodeType: 'record' }] }
        : AGENT_FILTERS,
    ...(opts.fileOnQuestion && { attachments: [{ recordId: FILE, recordName: 'notes.pdf' }] }),
  })
  const labelVer = new Types.ObjectId().toHexString()
  const card = store.addMessage(session, {
    messageType: 'bot_response',
    content: CARD,
    requestedBy: ASKER,
    inReplyTo: asked._id,
    labelVer,
    parts: CARD_PARTS,
    provenance: {
      v: 5,
      ver: labelVer,
      contentHash: labelContentHash(CARD, CARD_PARTS),
      direct: { records: [], vrids: [], nodes: [], saVrids: [], personal: [], agents: [{ key: SVC, kind: 'service' }], chat: [], projects: [], marks: [] },
      parents: [],
      complete: true,
      tagset: 1,
      pub: false,
    },
  })
  return { store, ai, session, card }
}

/** The asker opens only `readable`: never the agent's knowledge, which the agent reads as itself. */
const recordCheck = (ai: FakeAIBackend, readable: readonly string[] = [], published: readonly string[] = []): void => {
  ai.replyWith(/\/api\/v1\/chat\/records\/access$/, (call: RecordedCall) => ({
    status: 200,
    body: { accessible: ((call.body.recordIds as string[] | undefined) ?? []).filter((id) => readable.includes(id)), published, accessibleUrls: [], unmatchedUrls: [] },
  }))
}

const EARLIER = 'An earlier answer, rewritten since.'

/**
 * The card's answer as the asker's model is sent it; `cites` adds a citation of a record the label does not name, and
 * `earlier` reads the answer at an earlier version than the store now holds (its own label bound to its own text).
 * `after` puts an answer that names nobody before it, and `ownerUnknown` reads the chat without its owner.
 */
const cardAsSent = async (w: ReturnType<typeof chat>, opts: { cites?: boolean; earlier?: boolean; after?: Record<string, unknown>; ownerUnknown?: boolean } = {}) => {
  const earlierVer = new Types.ObjectId().toHexString()
  const rows = w.store.messagesOf(w.session._id).map((row) => {
    if (String(row._id) !== String(w.card._id)) return row
    if (opts.cites) return { ...row, citations: [{ citationData: { metadata: { recordId: CITED } } }] }
    if (opts.earlier)
      return { ...row, content: EARLIER, labelVer: earlierVer, provenance: { ...(row.provenance as object), ver: earlierVer, contentHash: labelContentHash(EARLIER, row.parts as never) } }
    return row
  })
  if (opts.after) {
    const row = { sessionId: w.session._id, orgId: ORG, createdAt: new Date(0) }
    rows.unshift(
      { ...row, _id: new Types.ObjectId(), seq: -1, messageType: 'user_query', content: 'an earlier question' } as never,
      { ...row, _id: new Types.ObjectId(), seq: 0, messageType: 'bot_response', content: 'An earlier answer.', ...opts.after } as never,
    )
  }
  const history = await includableRows(
    { userId: ASKER, orgId: ORG, member: true },
    { ...(w.session.toObject() as object), ...(opts.ownerUnknown && { userId: undefined, initiator: undefined }) } as never,
    await historyForModel(appConfig, viewerOf(ASKER, ORG), rows as never, undefined, { agentKey: undefined, ownerId: ASKER }),
    { appConfig, unfiltered: rows, usableAgents: [SVC] },
  )
  return history.find((r) => String((r as { _id?: unknown })._id) === String(w.card._id)) as Record<string, unknown>
}

describe("a service agent's answer the history filter emptied", () => {
  beforeEach(() => {
    // Answers are judged by their labels; there are no rows from before them.
    configureVisibility({ switchAt: async () => undefined, labelRule: async () => true, closures: undefined })
    accessCheckBreakers.reset()
    registerAppUpstreams(appConfig)
  })
  afterEach(() => {
    sinon.restore()
    resetVisibility()
    registerUpstreams({})
  })

  it('goes as stored, sealed, when only its question filters (the agent knowledge) emptied it', async () => {
    const w = chat()
    recordCheck(w.ai)

    const card = await cardAsSent(w)

    expect(card).to.include({ content: CARD, _ref: String(w.card._id) })
    expect(card).to.not.have.property('answerHidden')
  })

  it('stays emptied when it cites a record its label does not name and the asker cannot open', async () => {
    const w = chat()
    recordCheck(w.ai)

    const card = await cardAsSent(w, { cites: true })

    expect(card.answerHidden).to.not.equal(undefined)
    expect(card.content).to.equal('')
    expect(card).to.not.have.property('_ref')
  })

  it('goes when the asker can open the record it cites', async () => {
    const w = chat()
    recordCheck(w.ai, [CITED])

    const card = await cardAsSent(w, { cites: true })

    expect(card).to.include({ content: CARD, _ref: String(w.card._id) })
  })

  it('stays emptied when its question names with @ a record the asker can no longer open', async () => {
    const w = chat({ named: true })
    recordCheck(w.ai)

    const card = await cardAsSent(w)

    expect(card.answerHidden).to.not.equal(undefined)
    expect(card).to.not.have.property('_ref')
  })

  it('stays emptied when a question saved before the @ flag names a record the asker can no longer open', async () => {
    const w = chat({ namedBeforeTheFlag: true })
    recordCheck(w.ai)

    const card = await cardAsSent(w)

    expect(card.answerHidden).to.not.equal(undefined)
    expect(card.content).to.equal('')
    expect(card).to.not.have.property('_ref')
  })

  it('goes when a question saved before the @ flag names a record the asker can open', async () => {
    const w = chat({ namedBeforeTheFlag: true })
    recordCheck(w.ai, [NAMED])

    const card = await cardAsSent(w)

    expect(card).to.include({ content: CARD, _ref: String(w.card._id) })
  })

  it('stays emptied when the version read is not the one the store holds now, which the label check judged', async () => {
    const w = chat()
    recordCheck(w.ai)

    const card = await cardAsSent(w, { earlier: true })

    expect(card.answerHidden).to.not.equal(undefined)
    expect(card).to.not.have.property('_ref')
    expect(JSON.stringify(card)).to.not.include(EARLIER)
  })

  it('stays emptied after an answer that names nobody in a chat whose owner is not known: that one is never taken for the asker’s', async () => {
    // A record published to the asker counts as open for their own answers only.
    const after = { sourcesRead: { recordIds: [NAMED], complete: true }, sourcesGiven: { recordIds: [], complete: true } }
    const w = chat()
    recordCheck(w.ai, [], [NAMED])
    // The record is closed to the asker, so the history asks whether it was deleted: it was not.
    sinon.stub(getConversationRepository(), 'listRedactedRecordIds').resolves([])
    sinon.stub(getConversationRepository(), 'listLabelledAnswers').callsFake(answersWithoutLabels)

    expect(await cardAsSent(w, { after })).to.include({ content: CARD, _ref: String(w.card._id) })
    const card = await cardAsSent(w, { after, ownerUnknown: true })
    expect(card.answerHidden).to.not.equal(undefined)
    expect(card).to.not.have.property('_ref')
  })

  it('stays emptied when its question carries a file the asker can no longer open', async () => {
    const w = chat({ fileOnQuestion: true })
    recordCheck(w.ai)

    const card = await cardAsSent(w)

    expect(card.answerHidden).to.not.equal(undefined)
    expect(card).to.not.have.property('_ref')
  })
})

describe('an answer of an agent’s chat that names nobody, in the history of a turn', () => {
  const ANSWER = 'The launch moved to May.'
  const OTHER = new Types.ObjectId().toHexString()

  beforeEach(() => {
    configureVisibility({ switchAt: async () => undefined, labelRule: async () => false, closures: undefined })
    accessCheckBreakers.reset()
    registerAppUpstreams(appConfig)
  })
  afterEach(() => {
    sinon.restore()
    resetVisibility()
    registerUpstreams({})
  })

  /** What `sender`'s model is told of the owner's answer, which cites a record the agent opens, while they open `opens`; `replies`: to a question that replies to it. */
  const told = async (sender: string, opens: string[], replies = false) => {
    const store = new InMemoryChatStore()
    store.install()
    const ai = new FakeAIBackend()
    ai.install()
    ai.replyWith(/\/api\/v1\/chat\/records\/access$/, ({ body }: RecordedCall) => ({
      status: 200,
      body: { ...(body.agentKey !== undefined && { agentKey: body.agentKey }), accessible: body.agentKey === SVC ? [CITED] : opens, accessibleUrls: [], unmatchedUrls: [] },
    }))
    const session = store.addSession({ orgId: ORG, userId: ASKER, initiator: ASKER, sessionType: 'agent', agentKey: SVC, isShared: true, sharedWith: [{ userId: OTHER, accessLevel: 'write' }], aclVersion: 0 })
    store.addMessage(session, { messageType: 'user_query', content: 'When is the launch?' })
    const written = store.addMessage(session, {
      messageType: 'bot_response',
      content: ANSWER,
      sourcesRead: { recordIds: [CITED], complete: true, asAgent: true },
      sourcesGiven: { recordIds: [], complete: true },
    })
    const history = await historyForSender(
      { appConfig } as never,
      { conversation: session.toObject(), run: { requestedBy: sender } } as never,
      store.messagesOf(session._id).map((row) =>
        String(row._id) === String(written._id) ? { ...row, citations: [{ citationData: { metadata: { recordId: CITED } } }] } : row) as never[],
      replies ? { replyTargetId: String(written._id) } : {},
    )
    return (history as Array<{ _id?: unknown; content?: string }>).find((m) => String(m._id) === String(written._id))?.content
  }

  it('is its owner’s: told to them, and to another person only while they can open what it read', async () => {
    expect(await told(ASKER, [])).to.equal(ANSWER)
    sinon.restore()
    expect(await told(OTHER, [])).to.equal('')
    sinon.restore()
    expect(await told(OTHER, [CITED])).to.equal(ANSWER)
  })

  it('from before labels, replied to by a member who read the chat then: told to them only while they can open what it read', async () => {
    configureVisibility({ labelRule: async () => true, switchAt: async () => Date.now() + 60_000 })
    expect(await told(OTHER, [], true)).to.equal('')
    sinon.restore()
    expect(await told(OTHER, [CITED], true)).to.equal(ANSWER)
    sinon.restore()
    // It names a source, so not every member is known to have read it: only the reply brings it.
    expect(await told(OTHER, [CITED])).to.equal('')
  })
})
