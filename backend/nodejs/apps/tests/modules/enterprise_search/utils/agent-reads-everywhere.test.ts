import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { labelContentHash } from '../../../../src/modules/enterprise_search/services/conversation/privacy/label'
import { getConversationRepository } from '../../../../src/libs/repositories/conversation'
import {
  configureVisibility,
  readerView,
  resetVisibility,
  unlabelledAnswers,
  visibleRows,
  visibleToEach,
  type ReaderRow,
  type ReaderSession,
} from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { VerdictStore } from '../../../../src/modules/enterprise_search/services/conversation/privacy/verdict-store'
import { storedAnswerShown } from '../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { conversationForViewer, getMessages } from '../../../../src/modules/enterprise_search/utils/utils'
import { copySessionUpToMessage } from '../../../../src/modules/enterprise_search/utils/fork-conversation'
import { accessCheckBreakers } from '../../../../src/modules/enterprise_search/utils/access-check-breaker'
import { ChatAnswerClosure } from '../../../../src/modules/enterprise_search/schema/chat.answer.closure.schema'
import { FakeAIBackend, InMemoryChatStore, oid } from '../controller/chat-test-harness'
import { asRequestUser } from '../../../helpers/request-org-context'

/**
 * An answer that rests on what a service agent read as itself shows only while that agent can open it, wherever the
 * answer is judged: a copy of the chat, a reply that quotes it, a notice, a share, a search.
 */

const SVC = 'svc-agent'
const D = 'rec-of-the-agent'
const R = 'rec-somebody-attached'
const FACT = 'The budget is 4.2M'
const appConfig = { aiBackend: 'http://ai.test', iamBackend: 'http://iam.test', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' } as never
type How = 'its own run read it' | 'an earlier answer it was given did'

describe('an answer that rests on what a service agent read, wherever it is judged', () => {
  let rule: boolean
  /** What the agent opens now; `down`: the check can't be made. */
  let agent: 'opens' | 'lost' | 'down'
  let asked: Array<{ agentKey?: string; ids: string[] }>
  /** What the reader opens by their own access. */
  let mine: string[]
  let store: InMemoryChatStore
  let orgId: string, dana: string, carol: string, left: string, stranger: string, otherOrg: string

  beforeEach(() => {
    rule = true
    agent = 'opens'
    asked = []
    mine = []
    accessCheckBreakers.reset()
    registerAppUpstreams(appConfig)
    store = new InMemoryChatStore()
    store.install()
    ;[orgId, dana, carol, left, stranger, otherOrg] = Array.from({ length: 6 }, () => String(oid())) as [string, string, string, string, string, string]
    // A fork that fails removes what it wrote, its answers' closures with it.
    if (!('restore' in ChatAnswerClosure.deleteMany)) sinon.stub(ChatAnswerClosure, 'deleteMany').resolves({ acknowledged: true, deletedCount: 0 } as never)
    const backend = new FakeAIBackend()
    backend.install()
    backend.replyWith(/\/api\/v1\/chat\/records\/access$/, ({ body }) => {
      const agentKey = body.agentKey as string | undefined
      const ids = (body.recordIds as string[] | undefined) ?? []
      asked.push({ ...(agentKey !== undefined && { agentKey }), ids })
      if (agent === 'down') return { status: 503, body: {} }
      return {
        status: 200,
        body: {
          ...(agentKey !== undefined && { agentKey }),
          accessible: ids.filter((id) => (agentKey === undefined ? mine.includes(id) : agentKey === SVC && (id === D || id === R) && agent === 'opens')),
          deleted: [], published: [], publishedUnread: [], accessibleUrls: [], unmatchedUrls: [], names: {},
        },
      }
    })
    configureVisibility({
      appConfig: () => appConfig,
      labelRule: async () => rule,
      // The agent is of this organization; `left` may use it no more.
      canUseAgent: async (who) => who.orgId === orgId && who.userId !== left,
      isServiceAgent: async () => true,
      switchAt: async () => 0,
    })
  })
  afterEach(() => {
    resetVisibility()
    registerUpstreams({})
    sinon.restore()
  })

  const inOrg = <T>(f: () => Promise<T>): Promise<T> => asRequestUser({ orgId }, f)

  /** Dana's question to the agent and its answer, in a chat Carol and one who may use the agent no more read. */
  const world = async (how: How) => {
    const chat = store.addSession({
      orgId, userId: dana, initiator: dana, title: 'Budget', sessionType: 'agent', agentKey: SVC,
      isShared: true, sharedWith: [carol, left].map((userId) => ({ userId, accessLevel: 'write' })),
    } as never)
    const parts = [{ type: 'text', content: FACT }]
    const ver = String(oid())
    const own = how === 'its own run read it'
    store.addMessage(chat, { messageType: 'user_query', content: 'budget?', authorUserId: dana } as never)
    store.addMessage(chat, {
      messageType: 'bot_response', requestedBy: dana, content: FACT, parts, citations: [], labelVer: ver,
      sourcesRead: own ? { recordIds: [D], complete: true, asAgent: true } : { recordIds: [], complete: true },
      sourcesGiven: own ? { recordIds: [], complete: true } : { recordIds: [], read: [D], asAgents: [{ agentKey: SVC, recordIds: [D] }], complete: true },
      provenance: {
        v: 5, ver, contentHash: labelContentHash(FACT, parts),
        direct: { records: [], vrids: [], nodes: [], saVrids: [D], personal: [], agents: [{ key: SVC, kind: 'service' }], chat: [], projects: [], marks: [] },
        parents: [], complete: true, tagset: 2, pub: false,
      },
    } as never)
    // As the store hands them out: plain rows, their ids as text.
    const plain = { ...(chat as unknown as { toObject(): object }).toObject(), _id: String(chat._id) }
    const [, row] = await inOrg(() => getMessages(String(chat._id), { orgId }))
    return { chat: plain as never as ReaderSession & { _id: unknown }, answer: row as ReaderRow & { _id: unknown }, ver }
  }

  /** The rows of a chat as its page gives them to `userId`. */
  const pageFor = async (userId: string, chat: object): Promise<Array<Record<string, unknown>>> => {
    const session = (typeof (chat as { toObject?: unknown }).toObject === 'function' ? (chat as { toObject(): object }).toObject() : chat) as { _id: unknown }
    const messages = await inOrg(() => getMessages(String(session._id), { orgId, populateCitations: true }))
    const out = await inOrg(() => conversationForViewer(appConfig, { userId, orgId }, { ...session, messages } as never, {} as never))
    return (out as { messages: Array<Record<string, unknown>> }).messages
  }
  const answerIn = (rows: ReadonlyArray<Record<string, unknown>>) => rows.find((m) => m.messageType === 'bot_response')

  const fork = async (w: Awaited<ReturnType<typeof world>>, userId: string, org = orgId) => {
    const { conversation } = await asRequestUser({ orgId: org }, () =>
      copySessionUpToMessage(w.chat as never, String(w.answer._id), userId, org, { sessionType: 'agent', agentKey: SVC }),
    )
    const stored = store.messagesOf(conversation._id).find((m) => m.messageType === 'bot_response') as { content?: string } | undefined
    return { conversation, stored }
  }
  const failureOf = (run: Promise<unknown>): Promise<Error & { statusCode?: number }> =>
    run.then(() => expect.fail('it went through'), (error: Error) => error)

  for (const how of ['its own run read it', 'an earlier answer it was given did'] as const) {
    describe(how, () => {
      it("a member's copy keeps the answer only while the agent opens the record, and shows it again once it does", async () => {
        const w = await world(how)
        const { conversation, stored } = await fork(w, carol)
        expect(stored?.content).to.equal(FACT)
        expect(answerIn(await pageFor(carol, conversation))?.content).to.equal(FACT)
        agent = 'lost'
        const hidden = answerIn(await pageFor(carol, conversation))
        expect(JSON.stringify(hidden)).to.not.include(FACT)
        expect(hidden?.answerHidden).to.include({ redacted: true })
        agent = 'opens'
        expect(answerIn(await pageFor(carol, conversation))?.content).to.equal(FACT)
        // Read once lost: a copy made then holds none of it.
        agent = 'lost'
        expect((await fork(w, carol)).stored).to.equal(undefined)
      })

      it("the asker's own copy keeps their answer, hidden while the agent can't open the record", async () => {
        const w = await world(how)
        for (const on of [true, false]) {
          rule = on
          agent = 'lost'
          const { conversation, stored } = await fork(w, dana)
          expect(stored?.content, `rule ${on}`).to.equal(FACT)
          expect(JSON.stringify(answerIn(await pageFor(dana, conversation)))).to.not.include(FACT)
          agent = 'opens'
          expect(answerIn(await pageFor(dana, conversation))?.content, `rule ${on}`).to.equal(FACT)
        }
      })

      it("a check that can't be made refuses a member's fork, to try again, and leaves no copy; the asker's own goes through", async () => {
        const w = await world(how)
        agent = 'down'
        const before = store.sessions.length
        const error = await failureOf(fork(w, carol))
        expect(error.statusCode).to.equal(503)
        expect(error.message).to.include('try again')
        expect(store.sessions.length, 'no half-made fork stays').to.equal(before)
        const { conversation, stored } = await fork(w, dana)
        expect(stored?.content).to.equal(FACT)
        accessCheckBreakers.reset()
        expect(JSON.stringify(answerIn(await pageFor(dana, conversation)))).to.not.include(FACT)
      })

      it('someone who may not use the agent, and a member with the rule off, are given no copy of it', async () => {
        const w = await world(how)
        for (const now of ['opens', 'lost'] as const) {
          agent = now
          rule = true
          expect((await fork(w, left)).stored, now).to.equal(undefined)
          rule = false
          expect((await fork(w, carol)).stored, now).to.equal(undefined)
        }
      })

      it('a person of another organization is given nothing, copied, judged or told', async () => {
        const w = await world(how)
        expect((await failureOf(fork(w, stranger, otherOrg))).message).to.equal('Message not found')
        for (const now of ['opens', 'lost'] as const) {
          agent = now
          const reader = { userId: stranger, orgId: otherOrg }
          const id = String(w.answer._id)
          const seen = await asRequestUser({ orgId: otherOrg }, () => visibleRows(reader, w.chat, [w.answer]))
          expect(seen.get(id)?.verdict, now).to.not.be.oneOf(['visible', 'consented'])
          const [told] = await asRequestUser({ orgId: otherOrg }, () => visibleToEach([reader], w.chat, w.answer))
          expect(told?.verdict, now).to.not.be.oneOf(['visible', 'consented'])
        }
      })

      it('a notice, a share and a search show it to the people who may use the agent, while the agent opens the record', async () => {
        const w = await world(how)
        const id = String(w.answer._id)
        const readers = [dana, carol, left].map((userId) => ({ userId, orgId }))
        const told = async (): Promise<Array<string | undefined>> =>
          (await inOrg(() => visibleToEach(readers, w.chat, w.answer, { member: true }))).map((v) => v?.verdict)
        const found = async (userId: string): Promise<string | undefined> =>
          (await inOrg(() => visibleRows({ userId, orgId, member: true }, w.chat, [w.answer], { member: true }))).get(id)?.verdict
        expect(await told()).to.deep.equal(['visible', 'visible', 'hidden'])
        expect(await found(carol)).to.equal('visible')
        agent = 'lost'
        expect(await told()).to.deep.equal(['hidden', 'hidden', 'hidden'])
        expect(await found(carol)).to.equal('hidden')
        agent = 'down'
        expect(await told()).to.deep.equal(['unchecked', 'unchecked', 'hidden'])
        rule = false
        agent = 'lost'
        accessCheckBreakers.reset()
        expect(await found(carol)).to.equal('hidden')
      })

      /** The answer as a search finds it: a row that says nothing of what its run read. */
      const matchOf = (w: Awaited<ReturnType<typeof world>>) => ({ _id: String(w.answer._id), sessionId: String(w.chat._id), messageType: 'bot_response' })
      const found = async (w: Awaited<ReturnType<typeof world>>, userId: string, fresh: boolean): Promise<string | undefined> =>
        (await inOrg(() => visibleRows({ userId, orgId, member: true }, w.chat, [matchOf(w)], { member: true, fresh }))).get(String(w.answer._id))?.verdict

      for (const on of [true, false])
        it(`a check whose rows say nothing of it, as a search's, reads it from the store, and confirms nothing when it can't (label rule ${on ? 'on' : 'off'})`, async () => {
          rule = on
          const w = await world(how)
          for (const userId of [dana, carol]) {
            agent = 'opens'
            expect(await found(w, userId, true)).to.equal('visible')
            agent = 'lost'
            expect(await found(w, userId, true)).to.equal('hidden')
          }
          agent = 'opens'
          configureVisibility({ labels: async () => { throw new Error('store down') } })
          expect(await found(w, dana, true)).to.equal('unchecked')
          expect(await found(w, carol, true)).to.not.equal('visible')
        })

      it('a verdict kept from an earlier check does not stand in for asking the agent', async () => {
        const kept = new VerdictStore()
        const writes = sinon.spy(kept, 'putMany')
        // Verdicts are kept while the reader's permission epochs and the chats' audiences can be read.
        configureVisibility({
          store: kept,
          epochs: { values: async (keys) => keys.map(() => '1') },
          audiences: async (_org, ids) => new Map(ids.map((id) => [id, 0])),
        })
        const w = await world(how)
        expect(await found(w, carol, false)).to.equal('visible')
        expect(writes.callCount, 'its label is judged and kept').to.equal(1)
        agent = 'lost'
        expect(await found(w, carol, false)).to.equal('hidden')
        agent = 'opens'
        expect(await found(w, carol, false)).to.equal('visible')
        expect(writes.callCount, 'the kept verdict was used each time').to.equal(1)
      })

      /** Dana's reply that quotes the answer, on a page that holds the answer or was cut before it. */
      const quoted = async (w: Awaited<ReturnType<typeof world>>, userId: string, page: 'whole' | 'cut', read: 'fetched' | 'at the end of a run' = 'fetched') => {
        const reply = {
          _id: String(oid()), sessionId: String(w.chat._id), orgId, seq: 9, messageType: 'user_query', authorUserId: dana, content: 'and next year?',
          createdAt: new Date(), replyTo: { messageId: String(w.answer._id), kind: 'answer', ver: w.ver, excerpt: FACT },
        }
        const rows = await inOrg(() => getMessages(String(w.chat._id), { orgId, populateCitations: true }))
        const view = await inOrg(() =>
          readerView({ userId, orgId }, w.chat, (page === 'whole' ? [...rows, reply] : [reply]) as object[], { member: true, appConfig, ...(read === 'fetched' && { perRecordFor: unlabelledAnswers }) }),
        )
        return (view.rows.at(-1) as unknown as { content: string; replyTo?: { excerpt?: string; withheld?: boolean } })
      }

      for (const on of [true, false])
        it(`a reply quotes it, on its page or past it, only while the agent opens the record (label rule ${on ? 'on' : 'off'})`, async () => {
          rule = on
          const w = await world(how)
          for (const page of ['whole', 'cut'] as const) {
            agent = 'opens'
            expect((await quoted(w, dana, page)).replyTo?.excerpt, page).to.equal(FACT)
            for (const now of ['lost', 'down'] as const) {
              agent = now
              for (const userId of [dana, carol, left]) {
                for (const read of ['fetched', 'at the end of a run'] as const) {
                  accessCheckBreakers.reset()
                  const { content, replyTo } = await quoted(w, userId, page, read)
                  expect(content).to.equal('and next year?')
                  expect(replyTo, `${page} ${now} ${read}`).to.include({ excerpt: '', withheld: true })
                }
              }
            }
          }
          agent = 'opens'
          rule = true
          for (const page of ['whole', 'cut'] as const) {
            expect((await quoted(w, carol, page)).replyTo?.excerpt).to.equal(FACT)
            expect((await quoted(w, left, page)).replyTo?.excerpt).to.equal('')
          }
        })
    })
  }

  describe('a source somebody attached that the agent read itself, which its label does not name', () => {
    /** `world`, with `R` attached to an earlier turn by Dana and read by the answer's run as the agent. */
    const attached = async (how: How) => {
      const w = await world(how)
      const rows = store.messages.filter((m) => String(m.sessionId) === String(w.chat._id)) as unknown as Array<Record<string, unknown>>
      const live = store.sessions.find((s) => String(s._id) === String(w.chat._id))
      const early = store.addMessage(live as never, {
        messageType: 'user_query', content: 'here it is', authorUserId: dana,
        attachments: [{ recordId: R, recordName: 'plan.txt', mimeType: 'text/plain', extension: 'txt', virtualRecordId: 'v-plan' }],
      } as never) as unknown as { seq: number }
      early.seq = 0
      const answer = rows[1] as { sourcesRead: { recordIds: string[] }; sourcesGiven: { read?: string[]; asAgents?: Array<{ recordIds: string[] }> } }
      if (how === 'its own run read it') answer.sourcesRead.recordIds = [D, R]
      else {
        answer.sourcesGiven.read = [D, R]
        answer.sourcesGiven.asAgents![0]!.recordIds = [D, R]
      }
      const stored = await inOrg(() => getMessages(String(w.chat._id), { orgId }))
      return { ...w, answer: stored.find((m) => String(m._id) === String(w.answer._id)) as unknown as ReaderRow & { _id: unknown } }
    }

    /** Where `userId` is given the answer's words. */
    const shownTo = async (w: Awaited<ReturnType<typeof world>>, userId: string): Promise<Record<string, boolean>> => {
      const id = String(w.answer._id)
      const reader = { userId, orgId }
      const rows = async () => inOrg(() => getMessages(String(w.chat._id), { orgId, populateCitations: true }))
      const read = async (perRecord: boolean) => {
        accessCheckBreakers.reset()
        const all = await rows()
        const reply = {
          _id: String(oid()), sessionId: String(w.chat._id), orgId, seq: 9, messageType: 'user_query', authorUserId: dana, content: 'and next year?',
          createdAt: new Date(), replyTo: { messageId: id, kind: 'answer', ver: w.ver, excerpt: FACT },
        }
        return JSON.stringify((await inOrg(() =>
          readerView(reader, w.chat, [...all, reply] as object[], { member: true, appConfig, ...(!perRecord && { perRecordFor: unlabelledAnswers }) }),
        )).rows)
      }
      const page = await inOrg(async () => conversationForViewer(appConfig, reader, { ...w.chat, messages: await rows() } as never, {} as never))
      const [told] = await inOrg(() => visibleToEach([reader], w.chat, w.answer, { member: true }))
      const found = await inOrg(() => visibleRows({ ...reader, member: true }, w.chat, [{ _id: id, sessionId: String(w.chat._id), messageType: 'bot_response' }], { member: true, fresh: true }))
      const { conversation, stored } = await fork(w, userId)
      return {
        page: JSON.stringify(page).includes(FACT),
        'page and quote': (await read(false)).includes(FACT),
        'end of a run and quote': (await read(true)).includes(FACT),
        copy: JSON.stringify([stored ?? null, await pageFor(userId, conversation)]).includes(FACT),
        // One judged as from before labels is the per-record view's to show, as who sends a notice asks it.
        'share or notice':
          ['visible', 'consented'].includes(told?.verdict ?? '') &&
          (told?.basis !== 'before_labels' ||
            (await inOrg(() => storedAnswerShown(appConfig, reader, String(w.chat._id), Number((w.answer as { seq?: unknown }).seq), () => dana)))),
        // With the rule off a search finds the searcher's own answers alone.
        search: rule && ['visible', 'consented'].includes(found.get(id)?.verdict ?? ''),
      }
    }

    for (const how of ['its own run read it', 'an earlier answer it was given did'] as const)
      for (const on of [true, false])
        it(`${how}: nobody who may not use the agent is given the answer anywhere (label rule ${on ? 'on' : 'off'})`, async () => {
          rule = on
          const w = await attached(how)
          for (const now of ['opens', 'lost'] as const) {
            agent = now
            for (const [where, shown] of Object.entries(await shownTo(w, left))) expect(shown, `${where}, the agent ${now}`).to.equal(false)
          }
          // The same answer is given to a member who may use it, though they can't open what was attached.
          if (!on) return
          agent = 'opens'
          expect(await shownTo(w, carol)).to.include({ page: true, 'page and quote': true, copy: true, 'share or notice': true, search: true })
        })
  })

  it('rows that say nothing of it are read from the store together, once for the page', async () => {
    rule = false
    const w = await world('its own run read it')
    const page = Array.from({ length: 20 }, () => ({ _id: String(oid()), sessionId: String(w.chat._id), messageType: 'bot_response' }))
    const labels = sinon.fake(async (_org: string, ids: readonly string[]) => new Map(ids.map((id) => [id, { ...w.answer, _id: id } as ReaderRow])))
    configureVisibility({ labels })
    agent = 'lost'
    const verdicts = await inOrg(() => visibleRows({ userId: carol, orgId, member: true }, w.chat, page, { member: true }))
    expect(page.map((m) => verdicts.get(m._id)?.verdict)).to.deep.equal(page.map(() => 'hidden'))
    expect(labels.callCount).to.equal(1)
    expect(asked.filter((a) => a.agentKey === SVC)).to.have.length(1)
  })

  it("an answer read as an agent that nothing names is closed: hidden, left out of a member's copy, kept in the asker's", async () => {
    const parts = [{ type: 'text', content: FACT }]
    const ver = String(oid())
    const chat = store.addSession({ orgId, userId: dana, initiator: dana, title: 'Budget', sessionType: 'chat', isShared: true, sharedWith: [{ userId: carol, accessLevel: 'write' }] } as never)
    store.addMessage(chat, { messageType: 'user_query', content: 'budget?', authorUserId: dana } as never)
    const answer = store.addMessage(chat, {
      messageType: 'bot_response', requestedBy: dana, content: FACT, parts, citations: [], labelVer: ver,
      sourcesRead: { recordIds: [D], complete: true, asAgent: true }, sourcesGiven: { recordIds: [], complete: true },
      provenance: {
        v: 5, ver, contentHash: labelContentHash(FACT, parts),
        direct: { records: [], vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] },
        parents: [], complete: true, tagset: 2, pub: false,
      },
    } as never)
    const copyFor = async (userId: string) => {
      const { conversation } = await inOrg(() => copySessionUpToMessage(chat, String(answer._id), userId, orgId, { sessionType: 'chat' }))
      return { conversation, stored: store.messagesOf(conversation._id).find((m) => m.messageType === 'bot_response') as { content?: string } | undefined }
    }
    for (const on of [true, false]) {
      rule = on
      for (const userId of [dana, carol]) {
        const shown = answerIn(await pageFor(userId, chat))
        expect(JSON.stringify(shown)).to.not.include(FACT)
        expect(shown?.answerHidden, `rule ${on}`).to.include({ redacted: true })
        expect((shown?.answerHidden as { reason?: string }).reason, 'settled, not unconfirmed').to.not.equal('access_check_unavailable')
      }
      expect((await copyFor(carol)).stored, `rule ${on}`).to.equal(undefined)
      const own = await copyFor(dana)
      expect(own.stored?.content, `rule ${on}`).to.equal(FACT)
      expect(JSON.stringify(answerIn(await pageFor(dana, own.conversation)))).to.not.include(FACT)
    }
  })

  it("an answer given more than could be kept can't be checked for another reader of the agent's chat, and stays behind in their copy; its asker keeps it", async () => {
    const w = await world('its own run read it')
    const row = store.messages.find((m) => String(m._id) === String(w.answer._id)) as unknown as Record<string, unknown>
    row.sourcesRead = { recordIds: [], complete: true }
    row.sourcesGiven = { recordIds: [], readCut: true, tooMany: true, complete: false }
    const id = String(w.answer._id)
    const seen = async (userId: string) => (await inOrg(() => visibleRows({ userId, orgId, member: true }, w.chat, [{ ...w.answer, sourcesRead: row.sourcesRead, sourcesGiven: row.sourcesGiven }], { member: true, fresh: true }))).get(id)?.verdict
    expect(await seen(dana)).to.equal('visible')
    expect(await seen(carol)).to.equal('unchecked')
    expect(answerIn(await pageFor(dana, w.chat))?.content).to.equal(FACT)
    expect(JSON.stringify(answerIn(await pageFor(carol, w.chat)))).to.not.include(FACT)
    // Trying again would change nothing: the copy is made without it.
    expect((await fork(w, carol)).stored).to.equal(undefined)
    expect((await fork(w, dana)).stored?.content).to.equal(FACT)
  })

  describe('two answers of one turn, one lost and one that could not be checked', () => {
    /** Carol's page of the turn, with a card of hers; `order`: which of the two answers comes first. */
    const verdictsOf = async (order: 'lost first' | 'unchecked first', freshOne = false) => {
      const w = await world('its own run read it')
      const ver = String(oid())
      const { content, parts } = w.answer as unknown as { content: string; parts: object[] }
      const session = store.sessions.find((s) => String(s._id) === String(w.chat._id))!
      // Its label from the store: a chat's rows are read without it.
      const { provenance } = store.messages.find((m) => String(m._id) === String(w.answer._id)) as unknown as { provenance: object }
      const other = store.addMessage(session, {
        messageType: 'bot_response', requestedBy: dana, content, parts, citations: [], labelVer: ver, provenance: { ...provenance, ver },
        sourcesRead: { recordIds: [], complete: true }, sourcesGiven: { recordIds: [], readCut: true, tooMany: true, complete: false },
      } as never)
      const [question, lost, unchecked] = await inOrg(() => getMessages(String(w.chat._id), { orgId }))
      const card = { _id: String(oid()), sessionId: String(w.chat._id), orgId, messageType: 'tool_call', requestedBy: carol, content: 'card' }
      agent = 'lost'
      const answers = order === 'lost first' ? [lost, unchecked] : [unchecked, lost]
      const seen = await inOrg(() =>
        visibleRows({ userId: carol, orgId, member: true }, w.chat, [question, ...answers, card] as ReaderRow[], {
          member: true, ...(freshOne && { freshIds: [String(other._id)] }),
        }),
      )
      const verdictOf = (id: unknown) => seen.get(String(id))?.verdict
      return { lost: verdictOf(w.answer._id), unchecked: verdictOf(other._id), card: verdictOf(card._id) }
    }

    for (const order of ['lost first', 'unchecked first'] as const)
      it(`each says its own, and the turn's card goes with the lost one (${order})`, async () => {
        expect(await verdictsOf(order)).to.deep.equal({ lost: 'hidden', unchecked: 'unchecked', card: 'hidden' })
      })

    it('a new answer that could not be checked goes with the lost one beside it', async () => {
      for (const order of ['lost first', 'unchecked first'] as const)
        expect(await verdictsOf(order, true), order).to.deep.equal({ lost: 'hidden', unchecked: 'hidden', card: 'hidden' })
    })
  })

  it("with the label rule off, a reply quotes an answer from off its page only while its reader opens what it cites, read once for all of them", async () => {
    rule = false
    const closed = 'rec-closed'
    const chat = store.addSession({ orgId, userId: dana, initiator: dana, title: 'Budget', sessionType: 'chat', isShared: true, sharedWith: [{ userId: carol, accessLevel: 'write' }] } as never)
    const answers = [FACT, 'It grew by 3%'].map((content) => {
      store.addMessage(chat, { messageType: 'user_query', content: 'budget?', authorUserId: dana } as never)
      return store.addMessage(chat, {
        messageType: 'bot_response', requestedBy: dana, content, parts: [{ type: 'text', content }],
        citations: [{ citationId: store.addCitation({ content, chunkIndex: 0, citationType: 'vectordb|document', metadata: { recordId: closed, orgId } } as never)._id }],
        sourcesRead: { recordIds: [closed], complete: true }, sourcesGiven: { recordIds: [], complete: true },
      } as never)
    })
    const plain = { ...(chat as unknown as { toObject(): object }).toObject(), _id: String(chat._id) } as never as ReaderSession
    const reads = sinon.spy(getConversationRepository(), 'listMessages')
    const excerptsFor = async (userId: string) => {
      const page = answers.map((a, i) => ({
        _id: String(oid()), sessionId: String(chat._id), orgId, seq: 20 + i, messageType: 'user_query', authorUserId: userId, content: 'and next year?',
        createdAt: new Date(), replyTo: { messageId: String(a._id), kind: 'answer', excerpt: a.content },
      }))
      reads.resetHistory()
      const view = await inOrg(() => readerView({ userId, orgId }, plain, page as object[], { member: true, appConfig }))
      expect(reads.callCount, 'the chat is read once for the page').to.equal(1)
      return (view.rows as Array<{ content?: string; replyTo?: { excerpt?: string; withheld?: boolean } }>).map((m) => {
        expect(m.content).to.equal('and next year?')
        return m.replyTo
      })
    }
    for (const userId of [dana, carol]) {
      mine = [closed]
      expect((await excerptsFor(userId)).map((r) => r?.excerpt)).to.deep.equal([FACT, 'It grew by 3%'])
      mine = []
      for (const reply of await excerptsFor(userId)) expect(reply).to.include({ excerpt: '', withheld: true })
    }
  })

  describe('with the label rule off, a reply to an answer from off its page', () => {
    const NEXT = 'It grew by 3%'
    const closed = 'rec-closed'
    /** What Dana's answer `NEXT` is quoted as in a reply on Carol's page, which holds that reply alone. */
    const quotedTo = async (chat: { _id: unknown; toObject(): object }, answer: { _id: unknown }) => {
      const plain = { ...chat.toObject(), _id: String(chat._id) } as never as ReaderSession
      const reply = {
        _id: String(oid()), sessionId: String(chat._id), orgId, seq: 9000, messageType: 'user_query', authorUserId: carol, content: 'why?',
        createdAt: new Date(), replyTo: { messageId: String(answer._id), kind: 'answer', excerpt: NEXT },
      }
      const { rows } = await inOrg(() => readerView({ userId: carol, orgId }, plain, [reply] as object[], { member: true, appConfig }))
      return (rows[0] as { replyTo?: { excerpt?: string; withheld?: boolean } }).replyTo
    }
    const chatOf = (over: object) => {
      const chat = store.addSession({ orgId, userId: dana, initiator: dana, title: 'Budget', isShared: true, sharedWith: [{ userId: carol, accessLevel: 'write' }], ...over } as never)
      const add = (content: string, recordIds: string[], given: string[] = []) => {
        store.addMessage(chat, { messageType: 'user_query', content: 'budget?', authorUserId: dana } as never)
        return store.addMessage(chat, {
          messageType: 'bot_response', requestedBy: dana, content, parts: [{ type: 'text', content }], citations: [],
          sourcesRead: { recordIds, complete: true }, sourcesGiven: { recordIds: given, complete: true },
        } as never)
      }
      return { chat: chat as never as { _id: unknown; toObject(): object }, add }
    }

    beforeEach(() => {
      rule = false
    })

    it('quotes nothing of it when the chat before it is too long to read whole', async () => {
      const { chat, add } = chatOf({ sessionType: 'chat' })
      const answer = add(NEXT, [])
      expect(await quotedTo(chat, answer)).to.include({ excerpt: NEXT })
      const stored = (await inOrg(() => getMessages(String(chat._id), { orgId }))) as unknown as ReaderRow[]
      const last = stored[stored.length - 1] as ReaderRow
      configureVisibility({
        rowsUpTo: async (_org, _chat, _seq, limit) => [
          { ...last, seq: limit + 1 },
          ...Array.from({ length: limit - 1 }, (_, i) => ({ _id: String(oid()), sessionId: String(chat._id), seq: limit - i, messageType: 'user_query', authorUserId: dana, content: 'more' })),
        ],
      })
      expect(await quotedTo(chat, answer)).to.include({ excerpt: '', withheld: true })
    })

    for (const [whose, over] of [
      ["a project's", () => ({ sessionType: 'chat', projectId: oid() })],
      ["an agent's", () => ({ sessionType: 'agent', agentKey: 'plain-agent' })],
    ] as const) {
      it(`quotes it in ${whose} chat only while its page shows it, after an answer that read a source`, async () => {
        const { chat, add } = chatOf(over())
        add(FACT, [closed])
        // Its run was given the answer before it.
        const answer = add(NEXT, [], [closed])
        const onPage = async () => JSON.stringify(await pageFor(carol, chat)).includes(NEXT)
        mine = [closed]
        expect(await onPage()).to.equal(true)
        expect(await quotedTo(chat, answer)).to.include({ excerpt: NEXT })
        mine = []
        expect(await onPage()).to.equal(false)
        expect(await quotedTo(chat, answer)).to.include({ excerpt: '', withheld: true })
      })

      it(`quotes it in ${whose} chat as its page shows it, after a closed answer its run was not given`, async () => {
        const { chat, add } = chatOf(over())
        add(FACT, [closed])
        const answer = add(NEXT, [])
        mine = []
        const page = JSON.stringify(await pageFor(carol, chat))
        expect(page).to.include(NEXT).and.not.include(FACT)
        expect(await quotedTo(chat, answer)).to.include({ excerpt: NEXT })
      })
    }
  })

  it("another person's answer copied before copies said an agent read it: closed in the copy once the agent can't open it", async () => {
    const w = await world('its own run read it')
    const { conversation } = await fork(w, carol)
    const copy = store.messages.find((m) => String(m.sessionId) === String(conversation._id) && m.messageType === 'bot_response') as unknown as Record<string, unknown>
    // As such a copy was stored: what the run read, not who read it, and its label.
    copy.sourcesRead = { recordIds: [D], complete: true }
    copy.sourcesGiven = { recordIds: [], complete: true }
    expect(copy.copied).to.equal(true)
    // Its owner may open the record too: that alone does not keep it.
    mine = [D]
    expect(answerIn(await pageFor(carol, conversation))?.content).to.equal(FACT)
    asked = []
    agent = 'lost'
    expect(JSON.stringify(answerIn(await pageFor(carol, conversation)))).to.not.include(FACT)
    expect(asked.filter((a) => a.agentKey === SVC), 'one request for the page').to.have.length(1)
    agent = 'opens'
    expect(answerIn(await pageFor(carol, conversation))?.content).to.equal(FACT)
  })

  it("a search, whose rows are of many chats, judges an older answer as its own chat's agent, and a copy as its page does", async () => {
    const w = await world('its own run read it')
    const { conversation } = await fork(w, carol)
    const copy = store.messages.find((m) => String(m.sessionId) === String(conversation._id) && m.messageType === 'bot_response') as unknown as Record<string, unknown>
    copy.sourcesRead = { recordIds: [D], complete: true }
    copy.sourcesGiven = { recordIds: [], complete: true }
    // From before answers said who read their sources, and before labels.
    const older = store.messages.find((m) => String(m._id) === String(w.answer._id)) as unknown as Record<string, unknown>
    older.sourcesRead = { recordIds: [D], complete: true }
    // Stored rows are documents, whose fields `delete` leaves in place.
    for (const field of ['sourcesGiven', 'provenance', 'labelVer']) older[field] = undefined
    const searched = async (userId: string, id: unknown) =>
      inOrg(async () => {
        const rows = await getConversationRepository().listMessageLabels(orgId, [String(id)])
        const verdicts = await visibleRows({ userId, orgId, member: true }, { userId, orgId }, [...rows.values()], { member: true, ownerId: userId, fresh: true })
        return verdicts.get(String(id))?.verdict
      })
    const chats = sinon.spy(getConversationRepository(), 'findById')
    for (const [who, id, opens] of [[dana, older._id, []], [carol, copy._id, [D]]] as const) {
      mine = [...opens]
      agent = 'opens'
      expect(await searched(who, id)).to.equal('visible')
      agent = 'lost'
      expect(await searched(who, id)).to.equal('hidden')
    }
    // Only the answer that does not say it needs its chat read.
    expect(chats.callCount).to.equal(2)
    chats.restore()
    agent = 'opens'
    sinon.stub(getConversationRepository(), 'findById').rejects(new Error('down'))
    expect(await searched(dana, older._id)).to.equal('unchecked')
  })

  it('asks the access service about the agent once for one check, whatever else that check asks', async () => {
    const w = await world('its own run read it')
    await inOrg(() => visibleRows({ userId: carol, orgId, member: true }, w.chat, [w.answer], { member: true }))
    expect(asked.filter((a) => a.agentKey === SVC)).to.deep.equal([{ agentKey: SVC, ids: [D] }])
    asked = []
    await pageFor(carol, w.chat)
    expect(asked.filter((a) => a.agentKey === SVC)).to.have.length(1)
  })
})
