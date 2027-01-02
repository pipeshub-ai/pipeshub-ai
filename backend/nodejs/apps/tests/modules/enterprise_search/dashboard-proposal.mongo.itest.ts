/**
 * A suggested dashboard as a real MongoDB keeps it: read, forked, branched, compared, searched in the archive, sent to
 * somebody else's model, handed over with the chat and deleted. By the owner of the chat, a member and somebody outside it,
 * none of them the one who asked, with every source open to them. The other routes are in dashboard-proposal-routes.test.ts.
 */
import 'reflect-metadata'
import { expect } from 'chai'
import mongoose from 'mongoose'
import sinon from 'sinon'
import { asAccount } from '../../../src/libs/context/orgContext'
import { registerUpstreams } from '../../../src/libs/http/upstream-call'
import { getConversationRepository } from '../../../src/libs/repositories/conversation'
import * as drain from '../../../src/libs/repositories/drain'
import { proposalsInChats } from '../../../src/modules/dashboards/services/proposal-origin'
import { redactRecordsEverywhere } from '../../../src/modules/enterprise_search/controller/es_controller'
import { ChatSessionMessage } from '../../../src/modules/enterprise_search/schema/chat.session.message.schema'
import { ChatSession } from '../../../src/modules/enterprise_search/schema/chat.session.schema'
import { labelContentHash } from '../../../src/modules/enterprise_search/services/conversation/privacy/label'
import { configureVisibility, resetVisibility } from '../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { ChatCompareFeature } from '../../../src/modules/enterprise_search/utils/chat-compare-feature'
import { Project } from '../../../src/modules/projects/schema/project.schema'
import { ProjectService } from '../../../src/modules/projects/services/project.service'
import { registerAppUpstreams } from '../../../src/modules/tokens_manager/config/config'
import { Users } from '../../../src/modules/user_management/schema/users.schema'
import { FakeAIBackend, FakeQuery, oid, settle } from './controller/chat-test-harness'
import { AGENT_KEY } from './helpers/conversation-routes'
import { buildRouters } from './helpers/conversation-world'
import { invokeRoute } from './helpers/route-invoker'

const URI = process.env.MONGO_IT_URI
const WORDS = [
  'Quokkatitle', 'Quokkafilter', 'Quokkaperson', '73219', 'Quokkareason', 'Quokkanarration', 'dpr_quokka', 'u-quokka-9',
  'dashboards__', 'dashboard_proposal', 'Quokkafollow',
]
/** A record named in the words by its id, and one that was only counted. */
const [NAMED, COUNTED] = ['epic-1', 'counted-1']
const DEFINITION = {
  schemaVersion: 1, title: 'Quokkatitle', timezone: 'viewer',
  queries: { audience: { where: [{ field: 'labels', in: ['Quokkafilter'] }, { parent: { ids: [NAMED] } }, { person: { role: 'assignee', ids: ['u-quokka-9'] } }] } },
  tiles: [{ type: 'number', title: 'Quokkatitle', width: 'third', query: 'audience' }],
}
const SAID = 'I suggested Quokkatitle: 73219 with Quokkafilter for Quokkaperson.'
const [ORG, ASKER, OWNER, READER, HEIR, OUTSIDER] = [oid(), oid(), oid(), oid(), oid(), oid()]
type Kind = 'chat' | 'agent'
type Lists = 'as built' | 'open'

const step = (toolName: string) => ({
  type: 'tool_call', toolCallId: `c-${toolName}`, toolName, displayName: 'Suggested a dashboard', status: 'completed', args: JSON.stringify({ definition: DEFINITION }),
  argsSummary: 'Quokkanarration', resultPreview: '{"counts":"Quokkaperson"}', resultSummary: 'Quokkaperson 73219',
})
const rowOf = (asker: unknown, suggested: boolean, lists: Lists, more: Record<string, unknown> = {}): Record<string, unknown> => {
  const tools = suggested ? ['dashboards__preview', 'dashboards__propose'] : ['knowledgegraph__search']
  const parts = [
    { type: 'reasoning', content: 'Quokkareason' }, { type: 'text', content: 'Quokkanarration' }, ...tools.map(step), { type: 'text', content: SAID, isFinal: true },
    ...(suggested ? [{ type: 'dashboard_proposal', proposalId: 'dpr_quokka', definition: DEFINITION }] : []),
  ]
  const ver = String(oid())
  const direct = { records: [NAMED, COUNTED], vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] }
  return {
    messageType: 'bot_response', requestedBy: asker, content: SAID, parts, runId: 'run-quokka', followUpQuestions: [{ question: 'Quokkafollow', confidence: 'High', reasoning: 'x' }],
    sourcesRead: lists === 'open'
      ? { recordIds: [NAMED], complete: true, callsCounted: true, memories: false, allNamed: true }
      : { recordIds: [NAMED], complete: false },
    sourcesGiven: { recordIds: [], complete: true }, labelVer: ver,
    provenance: { v: 5, ver, contentHash: labelContentHash(SAID, parts), direct, parents: [], complete: lists === 'open', tagset: 2, pub: false },
    ...more,
  }
}
const inside = (value: unknown, but: string[] = []): string[] => {
  const text = JSON.stringify(value ?? null)
  return WORDS.filter((word) => !but.includes(word) && text.includes(word))
}

;(URI ? describe : describe.skip)('a suggested dashboard in a real MongoDB', function () {
  this.timeout(120_000)
  let ai: FakeAIBackend
  let routers: ReturnType<typeof buildRouters>
  let labels = true

  before(async () => {
    await mongoose.connect(URI as string, { dbName: `dashboard_proposal_${process.pid}_${Date.now()}` })
    await ChatSession.syncIndexes()
    await ChatSessionMessage.syncIndexes()
  })
  after(async () => {
    await mongoose.connection.dropDatabase()
    await mongoose.disconnect()
  })
  beforeEach(() => {
    labels = true
    registerAppUpstreams({ aiBackend: 'http://ai.test', jwtSecret: 'j', scopedJwtSecret: 's', iamBackend: 'http://iam.test' } as never)
    sinon.stub(drain, 'refuseIfDraining').resolves(false)
    sinon.stub(ChatCompareFeature, 'isEnabled').resolves(true)
    sinon.stub(ProjectService, 'getAccessibleProjectIds').resolves([])
    sinon.stub(ProjectService, 'orgHasTeamMembers').resolves(false)
    sinon.stub(ProjectService, 'touchActivity').resolves()
    sinon.stub(Project, 'findOne').callsFake((() => new FakeQuery(() => null)) as never)
    sinon.stub(Users, 'find').callsFake((() => new FakeQuery(() => [])) as never)
    ai = new FakeAIBackend()
    ai.install()
    ai.replyWith(/records\/access/, (request) => {
      const ids = Object.values(request.body).flat().filter((id) => typeof id === 'string')
      return { status: 200, body: { accessible: ids, accessibleUrls: ids, unmatchedUrls: [], deleted: [] } }
    })
    configureVisibility({
      labelRule: async () => labels,
      readable: async (_who: never, ids: Iterable<string>) => ({ readable: new Set(ids), asked: new Set(ids), deleted: new Set<string>(), failed: false, validUntil: Date.now() + 30_000 }),
    } as never)
    routers = buildRouters({ stop: false })
  })
  afterEach(async () => {
    registerUpstreams({})
    resetVisibility()
    sinon.restore()
    await ChatSession.deleteMany({})
    await ChatSessionMessage.deleteMany({})
  })

  const members = [ASKER, READER].map((userId) => ({ userId, accessLevel: 'write' as const }))
  const chat = async (suggested: boolean, { lists = 'open' as Lists, kind = 'chat' as Kind, over = {}, row = {}, asker = ASKER as unknown } = {}) => {
    const session = await ChatSession.create({
      sessionType: kind, ...(kind === 'agent' && { agentKey: AGENT_KEY, conversationSource: 'agent_chat' }), userId: OWNER, initiator: OWNER, orgId: ORG,
      title: 'Room', status: 'Complete', isShared: true, lastActivityAt: Date.now(), sharedWith: members, ...over,
    } as never) as unknown as { _id: unknown }
    const rows = [
      { messageType: 'user_query', content: 'Mine', authorUserId: OWNER, requestedBy: OWNER }, { messageType: 'bot_response', content: 'Yours', requestedBy: OWNER },
      { messageType: 'user_query', content: 'Make me one', authorUserId: asker, requestedBy: asker }, rowOf(asker, suggested, lists, row),
      { messageType: 'user_query', content: 'And now?', authorUserId: OWNER, requestedBy: OWNER }, { messageType: 'bot_response', content: 'Now this', requestedBy: OWNER },
    ].map((message, n) => ({ ...message, seq: n + 1, sessionId: session._id, orgId: ORG }))
    const made = await ChatSessionMessage.insertMany(rows)
    await ChatSession.updateOne({ _id: session._id as never }, { $set: { nextSeq: rows.length } })
    return { id: String(session._id), at: String(made[3]!._id), question: String(made[4]!._id), last: String(made[5]!._id) }
  }

  const ask = async (who: unknown, method: string, url: string, body: Record<string, unknown> = {}, kind: Kind = 'chat') => {
    const from = ai.calls.length
    const streamed = () => ai.calls.slice(from).some((c) => /\/stream(\?|$)/.test(c.url))
    const pending = invokeRoute(routers[kind], { method, url, body, user: { userId: String(who), orgId: String(ORG), email: 'x@example.com' }, request: { params: {} } })
    let ended = false
    void pending.then(() => { ended = true })
    for (let i = 0; i < 500 && !ended && !streamed(); i += 1) await new Promise((ok) => setTimeout(ok, 10))
    if (!ended && streamed()) {
      ai.send('TEXT_MESSAGE_CONTENT', { runId: 'run-root', messageId: 'm1', delta: 'Fine.' })
      ai.send('RUN_FINISHED', { runId: 'run-root', result: { answer: 'Fine.', citations: [], confidence: 'High' } })
      ai.finish()
    }
    const out = await Promise.race([pending, new Promise<undefined>((ok) => { setTimeout(() => ok(undefined), 8000) })])
    await settle(20)
    return {
      status: out?.status, refused: out?.error?.message, body: out?.body as Record<string, any> | undefined, frames: out?.res.events?.() ?? [],
      model: ai.calls.slice(from).filter((c) => !/records\/access/.test(c.url)).map((c) => c.body),
    }
  }
  const rowsOf = async (id: unknown) => (id === undefined ? [] : ChatSessionMessage.find({ sessionId: id }).lean())
  const madeBy = (body: Record<string, any> | undefined): unknown =>
    body?.conversation?._id ?? body?.conversationId ?? body?.branchConversationId ?? body?.branchId ?? body?.branch?._id ?? body?.session?._id ?? body?.id

  /** Where a word of the answer was met, by the way it was asked for. */
  const everyWay = async (suggested: boolean, kind: Kind, lists: Lists, failed: boolean): Promise<Record<string, string[]>> => {
    const met: Record<string, string[]> = {}
    const c = await chat(suggested, { lists, kind, row: failed ? { messageType: 'error' } : {} })
    const base = kind === 'chat' ? '' : `/${AGENT_KEY}/conversations`
    const note = (way: string, what: unknown, but: string[] = []) => {
      const words = inside(what, but)
      if (words.length > 0) met[way] = words
    }
    for (const [name, who] of [['the owner', OWNER], ['a member', READER], ['somebody else', OUTSIDER]] as const) {
      note(`${name} reads it`, await ask(who, 'get', `${base}/${c.id}`, {}, kind))
      note(`${name} says it helped`, await ask(who, 'post', `${base}/${c.id}/message/${c.at}/feedback`, { isHelpful: true }, kind))
      const fork = await ask(who, 'post', `${base}/${c.id}/message/${c.at}/fork`, {}, kind)
      note(`${name} forks it`, [fork, await rowsOf(madeBy(fork.body))])
    }
    if (kind === 'chat') {
      await ChatSession.updateOne({ _id: c.id }, { $set: { isShared: false, sharedWith: [] } })
      const branch = await ask(OWNER, 'post', `/${c.id}/compare/branch`, { userMessageId: c.question })
      note('the owner compares models', [branch, await rowsOf(madeBy(branch.body)), await ask(OWNER, 'get', `/${c.id}/compare`)])
      await ChatSession.updateOne({ _id: c.id }, { $set: { isShared: true, sharedWith: members } })
    }
    const chatMode = kind === 'chat' ? 'internal_search' : 'quick'
    note('the model that answers the owner again', await ask(OWNER, 'post', `${base}/${c.id}/message/${c.last}/regenerate`, { chatMode }, kind))
    note('the model that answers the owner next', await ask(OWNER, 'post', `${base}/${c.id}/messages/stream`, { query: 'More', chatMode }, kind))
    await ChatSession.updateOne({ _id: c.id }, { $set: { isArchived: true, archivedBy: OWNER, archives: [OWNER, READER, ASKER].map((userId) => ({ userId, archivedAt: new Date() })) } })
    for (const [name, who] of [['the owner', OWNER], ['a member', READER]] as const) {
      note(`${name} opens the archive`, await ask(who, 'get', '/show/archives'))
      for (const word of ['Quokkatitle', '73219', 'Quokkanarration', 'dpr_quokka']) {
        const found = await ask(who, 'get', `/show/archives/search?search=${word}&limit=100`)
        note(`${name} searches the archive for ${word}`, found, [word])
        if (JSON.stringify(found.body ?? null).includes(c.id)) met[`the search of ${name} for ${word} finds the chat`] = [word]
      }
    }
    return met
  }

  for (const kind of ['chat', 'agent'] as const) {
    for (const withLabels of [true, false]) {
      for (const failed of [false, true]) {
        it(`${kind}, ${withLabels ? 'labels' : 'no labels'}, ${failed ? 'a failure' : 'an answer'}: nobody but the asker is given a word of it`, async () => {
          labels = withLabels
          expect(await everyWay(true, kind, 'open', failed)).to.deep.equal({})
        })
      }
    }
  }

  it('an ordinary answer of the same words is met by these ways', async () => {
    const met = Object.keys(await everyWay(false, 'chat', 'open', false))
    expect(met).to.include.members([
      'the owner reads it', 'a member reads it', 'the owner forks it', 'the owner compares models', 'the model that answers the owner next',
      'the owner opens the archive',
    ])
  })

  it('its asker finds it in the archive by its words, so the search does look there', async () => {
    const c = await chat(true, { over: { userId: ASKER, initiator: ASKER, isShared: false, sharedWith: [], isArchived: true, archivedBy: ASKER } })
    for (const [word, found] of [['Quokkatitle', true], ['73219', true], ['nowhere', false]] as const)
      expect(JSON.stringify((await ask(ASKER, 'get', `/show/archives/search?search=${word}&limit=100`)).body).includes(c.id), word).to.equal(found)
  })

  const originFor = (userId: unknown, c: { id: string; at: string }) =>
    asAccount(String(ORG), String(userId), 'test', () =>
      proposalsInChats(getConversationRepository).originOf({ orgId: String(ORG), userId: String(userId), definition: DEFINITION, conversationId: c.id, messageId: c.at, proposalId: 'dpr_quokka' } as never))

  it('who takes the chat over reads, finds and is answered nothing of it, and saves nothing as suggested to them', async () => {
    // The asker had the chat alone: rows of its owner may name nobody.
    const c = await chat(true, {
      over: { userId: HEIR, isShared: false, sharedWith: [], metadata: { handedOver: [{ from: String(OWNER), seq: 6, at: new Date() }] } },
      row: { requestedBy: undefined }, asker: undefined,
    })
    expect(inside(await ask(HEIR, 'get', `/${c.id}`)), 'the page').to.deep.equal([])
    expect(inside(await ask(HEIR, 'post', `/${c.id}/messages/stream`, { query: 'More', chatMode: 'internal_search' })), 'the model').to.deep.equal([])
    expect(await originFor(HEIR, c)).to.equal('page')
    await ChatSession.updateOne({ _id: c.id }, { $set: { isArchived: true, archivedBy: HEIR } })
    for (const word of ['Quokkatitle', '73219', 'Quokkanarration', 'dpr_quokka'])
      expect(JSON.stringify((await ask(HEIR, 'get', `/show/archives/search?search=${word}&limit=100`)).body ?? null), word).to.not.include(c.id)
  })

  for (const [gone, what] of [[NAMED, 'named in it takes its words'], [COUNTED, 'only counted changes nothing']] as const) {
    it(`deleting a record ${what}`, async () => {
      const c = await chat(true, { lists: 'as built' })
      expect(await originFor(ASKER, c)).to.equal('proposal')
      await asAccount(String(ORG), String(ASKER), 'test', () => redactRecordsEverywhere(String(ORG), [gone], {}))
      const [stored] = await ChatSessionMessage.find({ _id: c.at }).lean()
      if (gone === NAMED) {
        expect(inside(stored), 'its names of tools and parts alone').to.deep.equal(['dpr_quokka', 'dashboards__', 'dashboard_proposal'])
        expect(await originFor(ASKER, c)).to.equal('page')
      } else {
        expect(inside(stored)).to.deep.equal(WORDS)
        expect(await originFor(ASKER, c)).to.equal('proposal')
      }
    })
  }

  it('a chat its asker deleted gives nothing of it back', async () => {
    const c = await chat(true, { over: { userId: ASKER, initiator: ASKER, isShared: false, sharedWith: [] } })
    await ChatSession.updateOne({ _id: c.id }, { $set: { isDeleted: true, deletedBy: ASKER } })
    expect(inside(await ask(ASKER, 'get', `/${c.id}`))).to.deep.equal([])
  })
})
