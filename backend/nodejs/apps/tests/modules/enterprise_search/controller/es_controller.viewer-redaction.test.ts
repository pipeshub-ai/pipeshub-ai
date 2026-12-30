import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { Types } from 'mongoose'
import { getConversationRepository } from '../../../../src/libs/repositories/conversation'
import { REDACTED, readableRecordIds, historyForModel, historyCardAccess, viewerOf, newReadable, redactMessagesFor, redactConversationFor } from '../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { CitationAccess } from '../../../../src/modules/agent-harness/projection/citation-access'
import { addComputedFields, formatPreviousConversations, redactRunConversationFor } from '../../../../src/modules/enterprise_search/utils/utils'
import {
  searchArchivedConversations,
  getAgentConversationById,
  getConversationById,
  getSearchById,
  shareSearch,
  listAllArchivesConversation,
  searchHistory,
} from '../../../../src/modules/enterprise_search/controller/es_controller'
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema'
import * as handOvers from '../../../../src/libs/repositories/conversation/hand-overs/mongo'
import { ChatSessionMessage } from '../../../../src/modules/enterprise_search/schema/chat.session.message.schema'
import EnterpriseSemanticSearch from '../../../../src/modules/enterprise_search/schema/search.schema'
import Citation from '../../../../src/modules/enterprise_search/schema/citation.schema'
import { setSemanticSearchRepository } from '../../../../src/libs/repositories/semantic-search'
import { IAMServiceCommand } from '../../../../src/libs/commands/iam/iam.service.command'
import { getUserRepository } from '../../../../src/libs/repositories/user'
import { runWithRequestContext } from '../../../../src/libs/context/request-context'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'
import { ProjectService } from '../../../../src/modules/projects/services/project.service'
import { Users } from '../../../../src/modules/user_management/schema/users.schema'
import { behindGuard, realGuards } from '../helpers/guarded-chat'
import { NO_RECORD_OPTIONS, RECORD_CHOICE_QUESTION } from '../../../../src/libs/utils/card-options-access'
import { MongoConversationRepository } from '../../../../src/libs/repositories/conversation/mongo'
import type { MessagePart } from '../../../../src/modules/agent-harness/projection/transcript'
import { engineTaskPart } from '../../../../src/modules/agent-harness/projection/transcript'
import { SharedArtifactService } from '../../../../src/modules/agent-harness/application/shared-artifacts'
import { InMemoryArtifactReadAccess } from '../../../../src/modules/agent-harness/adapters/in-memory-artifact-access'
import { conversationExtensions, useConversationExtensions } from '../../../../src/modules/enterprise_search/services/conversation/conversation-extensions'
import { configureVisibility, resetVisibility } from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { chatArchivesScope, withListScope } from '../helpers/list-scope'
import { VECTOR_EXAMPLES } from '../../agent-harness/support/canary-scan'
import { answersWithoutLabels } from '../helpers/unlabelled-store'

/**
 * A shared conversation, archive or saved search shows each viewer only the
 * citations, quoted excerpts and attachments they may read. The query service's
 * access check is stubbed at the AI-service command; everything else runs for real.
 */

const OWNER = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const VIEWER = 'cccccccccccccccccccccccc'
const ORG = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const SESSION = 'dddddddddddddddddddddddd'
const CIT_OK = 'eeeeeeeeeeeeeeeeeeeeeeee'
const CIT_NO = 'ffffffffffffffffffffffff'
const SECRET = 'SECRET-quarterly-numbers'
/** A citation the viewer may not read: upstream's redacted fields, plus the placeholder the chat renders (it keeps its [N] by its chunk). */
const withheld = (index: number, chunkIndex: number | null = 1) => ({
  redacted: true,
  reason: 'no_access',
  citationId: `unavailable-${index}`,
  citationData: { ...(chunkIndex === null ? {} : { chunkIndex }), unavailable: true },
})

const appConfig: any = {
  aiBackend: 'http://localhost:8000',
  jwtSecret: 'test-jwt-secret',
  scopedJwtSecret: 'test-scoped-secret',
}

const chain = (value: unknown): any => {
  const q: any = {}
  for (const m of ['select', 'sort', 'skip', 'limit', 'populate', 'lean', 'session']) q[m] = sinon.stub().returns(q)
  q.exec = sinon.stub().resolves(value)
  q.cursor = async function* () {
    yield* value as unknown[]
  }
  q.then = (ok: (v: unknown) => unknown, bad?: (e: unknown) => unknown) => Promise.resolve(value).then(ok, bad)
  return q
}

/** `rows` as the store has them, each with its place (`seq`): those a query's `seq` bounds select. */
const placed = (rows: any[], filter: any): any[] => {
  const { $gt = -Infinity, $lte = Infinity } = filter?.seq ?? {}
  return rows.map((m, i) => ({ seq: i + 1, ...m })).filter((m) => m.seq > $gt && m.seq <= $lte)
}

/** `ChatSessionMessage.find` as a page reads it: each query gets the rows its places, `sort`, `skip` and `limit` select. */
const pageReads = (stored: any[]): sinon.SinonStub =>
  (ChatSessionMessage.find as sinon.SinonStub).callsFake((filter: unknown) => {
    const rows = placed(stored, filter)
    let order = 1
    let skip = 0
    let limit: number | undefined
    const q: any = chain(undefined)
    q.sort = sinon.stub().callsFake((by: { seq: number }) => ((order = by.seq), q))
    q.skip = sinon.stub().callsFake((n: number) => ((skip = n), q))
    q.limit = sinon.stub().callsFake((n: number) => ((limit = n), q))
    const value = () =>
      (order === -1 ? [...rows].reverse() : rows).slice(skip, limit === undefined ? undefined : skip + limit).map((m) => ({ ...m }))
    q.exec = sinon.stub().callsFake(async () => value())
    q.then = (ok: (v: unknown) => unknown, bad?: (e: unknown) => unknown) => Promise.resolve(value()).then(ok, bad)
    return q
  })

const citation = (id: string, recordId: string, content: string) => ({
  _id: id,
  content,
  chunkIndex: 1,
  metadata: { recordId, recordName: `${recordId}.pdf`, connector: 'BOX', webUrl: `https://x/${recordId}`, orgId: ORG },
})

const answer = () => ({
  messageType: 'bot_response',
  content: 'The answer [1][2]',
  citations: [
    { citationId: citation(CIT_OK, 'rec-ok', 'readable text'), excerpt: 'readable excerpt' },
    { citationId: citation(CIT_NO, 'rec-no', SECRET), excerpt: SECRET, context: SECRET },
  ],
  attachments: [
    { recordId: 'att-ok', recordName: 'ok.pdf' },
    { recordId: 'att-no', recordName: 'hidden-name.pdf' },
  ],
})

const R_OK = '11111111-1111-4111-8111-111111111111'
const R_NO = '22222222-2222-4222-8222-222222222222'
const TOOL_TEXT = 'tool-output-as-written'
const OK_NAME = 'Readable page'
const SECRET_URL = `https://x/${SECRET}`

/** A stored answer with a readable and an unreadable record in every structure that names one. */
const richAnswer = () => ({
  ...answer(),
  referenceData: [
    { name: OK_NAME, recordId: R_OK, id: 'PA-1', webUrl: 'https://x/ok' },
    { name: SECRET, recordId: R_NO, id: 'PA-2', webUrl: SECRET_URL },
    { name: `${SECRET}-unidentified`, webUrl: SECRET_URL },
  ],
  reasoning: [{ content: 'I looked at the pages' }],
  tools: [{ toolName: 'read', toolResult: { id: R_NO, title: TOOL_TEXT } }],
  appliedFilters: {
    records: [
      { id: R_OK, name: OK_NAME },
      { id: R_NO, name: SECRET },
    ],
    apps: [{ id: 'app-ok-not-checked', name: 'no id match' }],
  },
  followUpQuestions: [{ question: 'And the budget?', confidence: 'High' }],
  parts: [
    { type: 'text', content: 'visible answer text', isFinal: true },
    { type: 'reasoning', content: 'thinking prose' },
    { type: 'tool_call', toolName: 'knowledgegraph__lookup_record', status: 'completed', args: `{"record_id":"${R_NO}"}`, resultPreview: `{"id":"${R_NO}","title":"${TOOL_TEXT}"}`, resultSummary: TOOL_TEXT, resultView: { rows: [{ id: R_NO, name: TOOL_TEXT }] }, artifactId: R_NO },
    { type: 'sub_agent', roleName: 'worker', parts: [{ type: 'tool_call', toolName: 'knowledgegraph__lookup_record', resultPreview: TOOL_TEXT }] },
    { type: 'text', content: 'narration between steps' },
  ],
})

/** Everything except record references is as the owner sees it; references to R_NO are gone. */
const expectRecordsOnlyRedacted = (message: any, readableToo = true, artifactsChecked = true) => {
  const wire = JSON.stringify({ ...message, tools: undefined, parts: undefined })
  expect(wire).to.not.contain(SECRET)
  expect(wire).to.not.contain(R_NO)
  expect(message.content).to.equal('The answer [1][2]')
  expect(message.reasoning).to.deep.equal([{ content: 'I looked at the pages' }])
  expect(message.followUpQuestions).to.have.length(1)
  expect(message.parts[0]).to.deep.equal({ type: 'text', content: 'visible answer text', isFinal: true })
  expect(message.parts[1]).to.deep.equal({ type: 'reasoning', content: 'thinking prose' })
  const hidden = { redacted: true, reason: 'no_access', name: 'Restricted source' }
  expect(message.referenceData[1]).to.deep.equal(hidden)
  expect(message.referenceData[2], 'no id but a name and url: hidden').to.deep.equal(hidden)
  expect(message.appliedFilters.records[1]).to.deep.equal(hidden)
  // Tool steps and results are shown as written (per-record redaction of them is a follow-up).
  expect(message.tools).to.deep.equal(richAnswer().tools)
  // The harness hides an artifact the viewer cannot read (SS0): its id leaves the tool step; the step stays as written.
  const parts = richAnswer().parts.map((part) => {
    if (!artifactsChecked || !('artifactId' in part)) return part
    return Object.fromEntries(Object.entries(part).filter(([key]) => key !== 'artifactId'))
  })
  expect(message.parts).to.deep.equal(parts)
  if (readableToo) {
    expect(message.referenceData[0].name).to.equal(OK_NAME)
    expect(message.appliedFilters.records[0].name).to.equal(OK_NAME)
  }
}

const req = (userId: string, extra: Record<string, unknown> = {}): any => ({
  headers: { authorization: 'Bearer t' },
  body: {},
  params: {},
  query: {},
  user: { userId, orgId: ORG },
  context: { requestId: 'r' },
  on: sinon.stub(),
  ...extra,
})

type Handler = (req: never, res: never, next: never) => Promise<unknown>

// Each handler runs behind the guard its route mounts, which also reads the chat with `ChatSession.findOne`.
const getChat = () => behindGuard(realGuards(), 'read', getConversationById(appConfig) as Handler, 'chat') as any
const getAgentChat = () => behindGuard(realGuards(), 'read', getAgentConversationById(appConfig) as Handler, 'agent') as any
const listArchives = () => withListScope(listAllArchivesConversation(appConfig) as Handler, 'chat', chatArchivesScope) as any
const searchArchives = () => withListScope(searchArchivedConversations(appConfig) as Handler, 'chat', chatArchivesScope) as any

const res = (): any => {
  const r: any = { status: sinon.stub(), json: sinon.stub() }
  r.status.returns(r)
  return r
}

/** Stubs the access route: it names `readable` as readable; `null` makes it fail. Returns the verdict calls seen (the
 * provenance pass after them, `include: ['provenance']`, asks readable records again and decides nothing). */
const askedUrls: string[] = []
const stubAccess = (readable: string[] | null, unmatched: string[] = [], deleted: string[] = []) => {
  askedUrls.length = 0
  const asked: string[][] = []
  sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
    if (this.uri.endsWith('/chat/records/access')) {
      const body = this.body ? JSON.parse(this.body) : {}
      if (body.include === undefined) asked.push(body.recordIds ?? [])
      askedUrls.push(...(body.webUrls ?? []))
      if (readable === null) throw new Error('access service down')
      return { statusCode: 200, data: { accessible: readable.filter((r) => !r.startsWith('http')), accessibleUrls: readable.filter((r) => r.startsWith('http')), unmatchedUrls: unmatched, deleted }, msg: '' } as any
    }
    return { statusCode: 200, data: {}, msg: '' } as any // the unrelated permission sync
  })
  return asked
}

const stubConversation = (messages: unknown[], sharedWith: unknown[] = [{ userId: VIEWER }], kind: { agentKey?: string } = {}) => {
  sinon.stub(ProjectService, 'getAccessibleProjectIds').resolves([])
  sinon.stub(ProjectService, 'orgHasTeamMembers').resolves(false)
  sinon.stub(Users, 'find').returns(chain([]))
  sinon.stub(ChatSession, 'findOne').returns(
    chain({ _id: SESSION, orgId: ORG, userId: OWNER, ...kind, title: 't', initiator: OWNER, isShared: true, sharedWith, status: 'complete' }),
  )
  sinon.stub(ChatSession, 'find').returns(chain([]))
  sinon.stub(ChatSessionMessage, 'countDocuments').resolves(messages.length)
  sinon.stub(ChatSessionMessage, 'find').returns(chain(messages))
}

/**
 * Per-record redaction applies to every message of another user. Answers that used a lost record
 * are hidden whole (tests below), so these use a question turn, where per-record redaction shows.
 */
const stubPeerConversation = (messages: unknown[]) =>
  stubConversation(messages.map((m) => ({ ...(m as object), messageType: 'user_query' })))

const fetchConversation = async (userId: string, handler: () => any = getChat) => {
  const r = res()
  const next = sinon.stub()
  await handler()(req(userId, { params: { conversationId: SESSION, agentKey: 'agent-1' } }), r, next)
  sinon.assert.notCalled(next)
  return r.json.firstCall.args[0].conversation.messages[0]
}

describe('shared chats: per-viewer citations', () => {
  afterEach(() => sinon.restore())

  it('a viewer gets a placeholder for each citation, excerpt and attachment they cannot read', async () => {
    const asked = stubAccess(['rec-ok', 'att-ok'])
    stubPeerConversation([answer()])
    const message = await fetchConversation(VIEWER)

    expect(message.citations).to.have.length(2)
    expect(message.citations[0].citationData.content).to.equal('readable text')
    expect(message.citations[1]).to.deep.equal(withheld(1))
    // upstream's wire contract holds for every org: a withheld citation carries its redacted fields
    expect(message.citations[1]).to.include(REDACTED)
    expect(message.attachments).to.deep.equal([{ recordId: 'att-ok', recordName: 'ok.pdf' }])
    const wire = JSON.stringify(message)
    for (const leaked of [SECRET, 'rec-no', 'att-no', 'hidden-name', CIT_NO]) expect(wire).to.not.contain(leaked)
    expect(asked.flat().sort()).to.deep.equal(['att-no', 'att-ok', 'rec-no', 'rec-ok'])
  })

  it('keeps every field and hides only the references to records the viewer cannot read', async () => {
    stubAccess(['rec-ok', R_OK])
    stubPeerConversation([richAnswer()])
    expectRecordsOnlyRedacted(await fetchConversation(VIEWER))
  })

  it('reference data with a vendor id is shown when the record at its address is readable', async () => {
    stubAccess(['https://jira/PA-1'])
    const rd = (id: string, webUrl?: string) => ({ name: `Ticket ${id}`, id, ...(webUrl && { webUrl }) })
    stubPeerConversation([{ ...answer(), referenceData: [rd('PA-1', 'https://jira/PA-1'), rd('PA-2', 'https://jira/PA-2'), rd('PA-3'), rd('PA-4', 'https://jira/unresolved')] }])
    const message = await fetchConversation(VIEWER)

    expect(message.referenceData[0].name).to.equal('Ticket PA-1')
    for (const i of [1, 2, 3]) expect(message.referenceData[i]).to.deep.equal({ redacted: true, reason: 'no_access', name: 'Restricted source' })
    expect(askedUrls.sort()).to.deep.equal(['https://jira/PA-1', 'https://jira/PA-2', 'https://jira/unresolved'])
  })

  it('a readable vendor id or recordId never admits an entry whose url is unreadable (Q3a)', async () => {
    stubAccess(['https://x/ok', R_OK])
    stubPeerConversation([{ ...answer(), referenceData: [{ name: SECRET, id: R_OK, webUrl: 'https://x/hidden' }] }])
    const message = await fetchConversation(VIEWER)
    expect(JSON.stringify(message.referenceData)).to.not.contain(SECRET)
  })

  it('a readable url is not a readable id, and a vendor id that equals one is ignored (Q3b)', async () => {
    stubAccess(['https://x/ok'])
    stubPeerConversation([{ ...answer(), referenceData: [
      { name: 'ok', id: 'PA-1', webUrl: 'https://x/ok' },
      { name: SECRET, id: 'https://x/ok', webUrl: 'https://x/hidden' },
      { name: `${SECRET}-by-record`, recordId: 'https://x/ok' },
    ] }])
    const message = await fetchConversation(VIEWER)
    expect(message.referenceData[0].name).to.equal('ok')
    expect(JSON.stringify(message.referenceData)).to.not.contain(SECRET)
  })

  it('vendor-id reference data stays hidden when the access check fails', async () => {
    stubAccess(null)
    stubPeerConversation([{ ...answer(), referenceData: [{ name: 'Ticket', id: 'PA-1', webUrl: 'https://jira/PA-1' }] }])
    const message = await fetchConversation(VIEWER)
    expect(message.referenceData[0].name).to.equal('Restricted source')
  })

  it('a failed access check hides every record reference but leaves the rest of the chat', async () => {
    stubAccess(null)
    stubPeerConversation([richAnswer()])
    const message = await fetchConversation(VIEWER)
    expectRecordsOnlyRedacted(message, false)
    expect(message.referenceData[0].redacted).to.equal(true)
    expect(message.reasoning).to.have.length(1)
  })

  it('the owner still gets every field and reference', async () => {
    stubAccess([])
    stubPeerConversation([richAnswer()])
    const message = await fetchConversation(OWNER)
    expect(message.parts[2].resultPreview).to.contain(TOOL_TEXT)
    expect(message.referenceData[1].name).to.equal(SECRET)
  })

  it('a non-200 reply from the access check redacts everything, even if it lists records', async () => {
    sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
      return this.uri.endsWith('/chat/records/access')
        ? ({ statusCode: 503, data: { accessible: ['rec-no', 'att-no'], accessibleUrls: ['https://x/rec-no'] } } as any)
        : ({ statusCode: 200, data: {} } as any)
    })
    stubPeerConversation([{ ...answer(), referenceData: [{ name: SECRET, id: 'v-1', webUrl: 'https://x/rec-no' }] }])
    const message = await fetchConversation(VIEWER)
    expect(message.citations).to.deep.equal([withheld(0), withheld(1)])
    expect(message.attachments).to.deep.equal([])
    expect(JSON.stringify(message)).to.not.contain(SECRET)
  })

  it('a malformed access reply (accessible is a string) admits nothing', async () => {
    sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: { accessible: 'r', accessibleUrls: ['https://x/r'] } } as any)
    const readable = await readableRecordIds(appConfig, { userId: VIEWER, orgId: ORG }, ['r'], ['https://x/r'])
    expect(readable.ids.size).to.equal(0)
    expect(readable.urls.size).to.equal(0)
  })

  it('an access reply whose list holds a non-string entry admits nothing', async () => {
    sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: { accessible: [['rec-no'], 'rec-ok'], accessibleUrls: [] } } as any)
    const readable = await readableRecordIds(appConfig, { userId: VIEWER, orgId: ORG }, ['rec-no', 'rec-ok'])
    expect(readable.ids.size).to.equal(0)
  })

  it('one read asks for its ids in one request, each id once', async () => {
    const asked = stubAccess([])
    const ids = Array.from({ length: 1203 }, (_, i) => `r${i % 1100}`)
    await readableRecordIds(appConfig, { userId: VIEWER, orgId: ORG }, ids)
    expect(asked.map((a) => a.length)).to.deep.equal([1100])
    expect(new Set(asked.flat()).size).to.equal(1100)
  })

  it('a citation whose document was deleted hides the answer as unconfirmed, never as record-free', async () => {
    stubAccess(['rec-ok'])
    stubConversation([{ messageType: 'bot_response', content: SECRET, citations: [{ citationId: null, excerpt: SECRET }] }])
    const message = await fetchConversation(VIEWER)
    expect(message.answerHidden).to.deep.equal({ redacted: true, reason: 'access_check_unavailable' })
    expect(JSON.stringify(message)).to.not.contain(SECRET)
  })

  it('the owner is recognised when the chat stores its initiator as an ObjectId', async () => {
    const asked = stubAccess([])
    stubPeerConversation([answer()])
    ;(ChatSession.findOne as sinon.SinonStub).returns(
      chain({ _id: SESSION, orgId: ORG, userId: new Types.ObjectId(OWNER), title: 't', initiator: new Types.ObjectId(OWNER), isShared: true, sharedWith: [{ userId: VIEWER }], status: 'complete' }),
    )
    const message = await fetchConversation(OWNER)
    expect(message.citations[1].citationData.content).to.equal(SECRET)
    expect(asked.length, 'the question\'s files and filters are checked for its answer').to.be.at.most(1)
  })

  it('an agent conversation opened by a project member or shared user is redacted too', async () => {
    stubAccess(['rec-ok', 'att-ok', R_OK])
    sinon.stub(ProjectService, 'getAccessibleProjectIds').resolves([])
    sinon.stub(ProjectService, 'orgHasTeamMembers').resolves(false)
    sinon.stub(Users, 'find').returns(chain([]))
    sinon.stub(ChatSession, 'findOne').returns(chain({ _id: SESSION, orgId: ORG, userId: OWNER, agentKey: 'agent-1', title: 't', initiator: OWNER, isShared: true, sharedWith: [{ userId: VIEWER }], status: 'complete' }))
    sinon.stub(ChatSession, 'find').returns(chain([]))
    sinon.stub(ChatSessionMessage, 'countDocuments').resolves(1)
    sinon.stub(ChatSessionMessage, 'find').returns(chain([{ ...richAnswer(), messageType: 'user_query' }]))
    const r = res()
    const next = sinon.stub()
    await getAgentChat()(req(VIEWER, { params: { conversationId: SESSION, agentKey: 'agent-1' } }), r, next)

    sinon.assert.notCalled(next)
    const message = r.json.firstCall.args[0].conversation.messages[0]
    expectRecordsOnlyRedacted(message)
    expect(message.citations[1]).to.deep.equal(withheld(1))
    expect(message.attachments).to.deep.equal([{ recordId: 'att-ok', recordName: 'ok.pdf' }])
  })

  it('the owner\'s own question is passed through untouched', async () => {
    stubAccess([])
    stubPeerConversation([answer()])
    const message = await fetchConversation(OWNER)

    expect(message.citations[1].citationData.content).to.equal(SECRET)
    expect(message.attachments[1].recordId).to.equal('att-no')
    expect(message.answerHidden).to.equal(undefined)
  })

  it('redacts everything when the access check fails', async () => {
    stubAccess(null)
    stubPeerConversation([answer()])
    const message = await fetchConversation(VIEWER)

    expect(message.citations).to.deep.equal([withheld(0), withheld(1)])
    expect(message.attachments).to.deep.equal([])
    expect(JSON.stringify(message)).to.not.contain(SECRET)
  })

  it('an archive redacts record references in another user\'s messages', async () => {
    stubAccess(['rec-ok', R_OK])
    const archived = { _id: SESSION, title: 't', initiator: OWNER, isShared: true, sharedWith: [{ userId: VIEWER }], updatedAt: new Date(), archivedBy: OWNER }
    sinon.stub(ChatSession, 'find').returns(chain([archived]))
    sinon.stub(ChatSession, 'countDocuments').resolves(1)
    sinon.stub(ChatSessionMessage, 'find').returns(chain([{ sessionId: SESSION, ...richAnswer(), messageType: 'user_query', citations: [], attachments: [] }]))
    const r = res()
    await listArchives()(req(VIEWER), r, sinon.stub())

    const message = r.json.firstCall.args[0].conversations[0].messages[0]
    // The archive list is redacted by record access only: the harness's artifact check runs on a conversation read.
    expectRecordsOnlyRedacted(message, true, false)
  })

  it('an archive of another user\'s chat resolves stored citation ids and redacts the same way', async () => {
    stubAccess(['rec-ok'])
    const archived = { _id: SESSION, title: 't', initiator: OWNER, isShared: true, sharedWith: [{ userId: VIEWER }], updatedAt: new Date(), archivedBy: OWNER }
    sinon.stub(ChatSession, 'find').returns(chain([archived]))
    sinon.stub(ChatSession, 'countDocuments').resolves(1)
    // Archives read messages unpopulated: citations are bare ids with the quoted excerpt beside them.
    sinon.stub(ChatSessionMessage, 'find').returns(
      chain([
        {
          sessionId: SESSION,
          messageType: 'user_query',
          citations: [{ citationId: CIT_OK, excerpt: 'readable excerpt' }, { citationId: CIT_NO, excerpt: SECRET, context: SECRET }],
          attachments: [],
        },
      ]),
    )
    sinon.stub(Citation, 'find').returns(
      chain([
        { _id: CIT_OK, metadata: { recordId: 'rec-ok' } },
        { _id: CIT_NO, metadata: { recordId: 'rec-no' } },
      ]),
    )
    const r = res()
    const next = sinon.stub()
    await listArchives()(req(VIEWER), r, next)

    sinon.assert.notCalled(next)
    const [citations] = [r.json.firstCall.args[0].conversations[0].messages[0].citations]
    expect(citations[0].excerpt).to.equal('readable excerpt')
    // A bare stored id: its chunk is not read.
    expect(citations[1]).to.deep.equal(withheld(1, null))
    expect(JSON.stringify(citations)).to.not.contain(SECRET)
  })

  it('a saved search shared with a viewer hides hits and records they cannot read', async () => {
    stubAccess(['rec-ok'])
    const search = {
      _id: 's1',
      userId: OWNER,
      query: 'q',
      citationIds: [citation(CIT_OK, 'rec-ok', 'readable text'), citation(CIT_NO, 'rec-no', SECRET)],
      records: { 'rec-ok': '{"name":"ok"}', 'rec-no': `{"name":"${SECRET}"}` },
    }
    sinon.stub(EnterpriseSemanticSearch, 'find').returns(chain([search]))
    const r = res()
    await getSearchById(appConfig)(req(VIEWER, { params: { searchId: SESSION } }), r, sinon.stub())

    const [out] = r.json.firstCall.args[0]
    expect(out.citationIds[0].content).to.equal('readable text')
    expect(out.citationIds[1]).to.deep.equal({ redacted: true, reason: 'no_access' })
    expect(Object.keys(out.records)).to.deep.equal(['rec-ok'])
    expect(JSON.stringify(out)).to.not.contain(SECRET)
  })

  it('a saved-search hit without metadata is redacted, not passed through', async () => {
    stubAccess(['rec-ok'])
    const search = { _id: 's1', userId: OWNER, query: 'q', citationIds: [{ _id: CIT_NO, content: SECRET }, null, citation(CIT_OK, 'rec-ok', 'readable text')], records: {} }
    sinon.stub(EnterpriseSemanticSearch, 'find').returns(chain([search]))
    const r = res()
    await getSearchById(appConfig)(req(VIEWER, { params: { searchId: SESSION } }), r, sinon.stub())

    const [out] = r.json.firstCall.args[0]
    expect(out.citationIds[0]).to.deep.equal({ redacted: true, reason: 'no_access' })
    expect(out.citationIds[1]).to.deep.equal({ redacted: true, reason: 'no_access' })
    expect(out.citationIds[2].content).to.equal('readable text')
  })

  it('an unpopulated citation id of a shared search is redacted, not passed through', async () => {
    stubAccess(['rec-ok'])
    const bare = new Types.ObjectId()
    const search = { _id: 's1', userId: OWNER, query: 'q', citationIds: [bare, citation(CIT_OK, 'rec-ok', 'readable text')], records: {} }
    sinon.stub(EnterpriseSemanticSearch, 'find').returns(chain([search]))
    sinon.stub(EnterpriseSemanticSearch, 'countDocuments').resolves(1)
    const r = res()
    await searchHistory(appConfig)(req(VIEWER), r, sinon.stub())

    const [out] = r.json.firstCall.args[0].searchHistory
    expect(out.citationIds).to.have.length(1)
    expect(out.citationIds[0].content).to.equal('readable text')
  })

  it('archive search leaves owner-only fields out for a user the chat is shared with', async () => {
    const owned = { _id: SESSION, userId: OWNER, initiator: OWNER, title: 't', isShared: true, sharedWith: [{ userId: VIEWER, accessLevel: 'read' }], failReason: SECRET, compactedSummary: SECRET, conversationErrors: [{ message: SECRET, requestedBy: OWNER }], source: 'assistant' }
    sinon.stub(ChatSessionMessage, 'aggregate').resolves([])
    // The caller's own matching answers, which the content search checks for them: none here.
    sinon.stub(ChatSessionMessage, 'find').returns(chain([]))
    // The content search first reads the sessions the caller may see.
    sinon.stub(ChatSession, 'find').returns(chain([{ _id: SESSION }]))
    sinon.stub(ChatSession, 'aggregate').resolves([owned] as never)
    sinon.stub(ChatSession, 'countDocuments').resolves(1)
    sinon.stub(Users, 'find').returns(chain([]))
    const run = async (userId: string) => {
      const r = res()
      const next = sinon.stub()
      await searchArchives()(req(userId, { query: { search: 't' } }), r, next)
      sinon.assert.notCalled(next)
      return r.json.firstCall.args[0].conversations[0]
    }
    expect(JSON.stringify(await run(VIEWER))).to.not.contain(SECRET)
    expect((await run(OWNER)).failReason).to.equal(SECRET)
  })

  it('archived list: a user the chat is shared with gets no owner-only fields, the owner does', async () => {
    stubAccess([])
    const archived = { _id: SESSION, userId: OWNER, initiator: OWNER, title: 't', isShared: true, sharedWith: [{ userId: VIEWER }], updatedAt: new Date(), archivedBy: OWNER, failReason: SECRET, compactedSummary: SECRET, conversationErrors: [{ message: SECRET, requestedBy: OWNER }] }
    sinon.stub(ChatSession, 'find').returns(chain([archived]))
    sinon.stub(ChatSession, 'countDocuments').resolves(1)
    sinon.stub(ChatSessionMessage, 'find').returns(chain([]))
    const run = async (userId: string) => {
      const r = res()
      await listArchives()(req(userId), r, sinon.stub())
      return r.json.firstCall.args[0].conversations[0]
    }
    expect(JSON.stringify(await run(VIEWER))).to.not.contain(SECRET)
    expect((await run(OWNER)).failReason).to.equal(SECRET)
  })

  it('every list that adds computed fields keeps owner-only fields for the owner only', () => {
    const c = { initiator: OWNER, sharedWith: [], failReason: SECRET, compactedSummary: SECRET, conversationErrors: [{ message: SECRET, requestedBy: OWNER }] }
    expect(JSON.stringify(addComputedFields(c as any, VIEWER))).to.not.contain(SECRET)
    expect(addComputedFields(c as any, OWNER).failReason).to.equal(SECRET)
  })

  it('the history of a shared search leaves out bare hit ids, keeping the spec\'s id-string array valid', async () => {
    stubAccess(['rec-ok'])
    const search = { _id: 's1', userId: OWNER, query: 'q', citationIds: [new Types.ObjectId(), citation(CIT_NO, 'rec-no', SECRET)], records: {} }
    sinon.stub(EnterpriseSemanticSearch, 'find').returns(chain([search]))
    sinon.stub(EnterpriseSemanticSearch, 'countDocuments').resolves(1)
    const r = res()
    await searchHistory(appConfig)(req(VIEWER), r, sinon.stub())

    const [out] = r.json.firstCall.args[0].searchHistory
    expect(out.citationIds).to.deep.equal([{ redacted: true, reason: 'no_access' }])
  })

  it('the search history lists hide unreadable records of a search shared with the viewer', async () => {
    stubAccess([])
    const search = { _id: 's1', userId: OWNER, query: 'q', citationIds: [CIT_NO], records: { 'rec-no': `{"name":"${SECRET}"}` } }
    sinon.stub(EnterpriseSemanticSearch, 'find').returns(chain([search]))
    sinon.stub(EnterpriseSemanticSearch, 'countDocuments').resolves(1)
    const r = res()
    await searchHistory(appConfig)(req(VIEWER), r, sinon.stub())

    expect(JSON.stringify(r.json.firstCall.args[0].searchHistory)).to.not.contain(SECRET)
  })

  it('a search the viewer owns, whose records are all readable, is returned untouched', async () => {
    const asked = stubAccess(['rec-no'])
    const search = { _id: 's1', userId: VIEWER, citationIds: [citation(CIT_NO, 'rec-no', SECRET)], records: { 'rec-no': 'x' } }
    sinon.stub(EnterpriseSemanticSearch, 'find').returns(chain([search]))
    const r = res()
    await getSearchById(appConfig)(req(VIEWER, { params: { searchId: SESSION } }), r, sinon.stub())

    expect(r.json.firstCall.args[0][0]).to.deep.equal(search) // a copy: the repository hands out plain rows
    expect(asked).to.have.length(1)
  })

  it('sharing a search answers with what its owner may read now, not with what the search once found', async () => {
    stubAccess(['rec-ok'])
    const stored = { _id: SESSION, userId: VIEWER, query: 'q', sharedWith: [], citationIds: [], records: { 'rec-ok': '{"name":"ok"}', 'rec-no': `{"name":"${SECRET}"}` } }
    setSemanticSearchRepository({
      findVisible: async () => stored,
      setSharing: async () => ({ ...stored, isShared: true }),
    } as never)
    sinon.stub(IAMServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: {} } as any)
    sinon.stub(getUserRepository(), 'listLiveByIds').callsFake(async (_orgId: string, ids: string[]) => ids.map((_id) => ({ _id })) as never)
    const r = res()
    const next = sinon.stub()
    try {
      await shareSearch(appConfig)(req(VIEWER, { params: { searchId: SESSION }, body: { userIds: [OWNER], accessLevel: 'read' } }), r, next)
    } finally {
      setSemanticSearchRepository()
    }

    expect(next.firstCall?.args[0]).to.equal(undefined)
    const out = r.json.firstCall.args[0]
    expect(out.isShared).to.equal(true)
    expect(Object.keys(out.records)).to.deep.equal(['rec-ok'])
    expect(JSON.stringify(out)).to.not.contain(SECRET)
  })

  describe('a search shared with a token limited to some knowledge', () => {
    const knowledgeLimit = { apps: ['app-1'], recordGroups: [], records: [] }
    /** Shares as such a token: the limit is on the account and on the request's context. */
    const share = async (readable: string[] | null, records: Record<string, string>, limited = true, hitOf?: string) => {
      stubAccess(readable)
      const stored = { _id: SESSION, userId: VIEWER, query: 'q', sharedWith: [], citationIds: [], records }
      const setSharing = sinon.stub().resolves({ ...stored, isShared: true })
      setSemanticSearchRepository({ findVisible: async (_o: string, _u: string, _id: string, opts?: { populateCitations?: boolean }) =>
        hitOf === undefined ? stored : { ...stored, citationIds: [opts?.populateCitations ? { _id: 'c1', content: 'text', metadata: { recordId: hitOf } } : 'c1'] }, setSharing } as never)
      const people = sinon.stub(getUserRepository(), 'listLiveByIds').callsFake(async (_orgId: string, ids: string[]) => ids.map((_id) => ({ _id })) as never)
      const limit = limited ? { knowledgeLimit } : {}
      const token = { userId: VIEWER, orgId: ORG, isOAuth: true, oauthScopes: ['semantic:write'], ...limit }
      const r = res()
      const next = sinon.stub()
      try {
        await runWithRequestContext({ userId: VIEWER, ...limit } as never, () =>
          shareSearch(appConfig)(req(VIEWER, { user: token, params: { searchId: SESSION }, body: { userIds: [OWNER], accessLevel: 'read' } }), r, next),
        )
      } finally {
        setSemanticSearchRepository()
      }
      return { status: next.firstCall?.args[0]?.statusCode, saved: setSharing.called, asked: people.called, body: r.json.firstCall?.args[0] }
    }

    it('is shared when the token reads all it found', async () => {
      const { status, saved, body } = await share(['rec-ok'], { 'rec-ok': '{"name":"ok"}' })
      expect([status, saved]).to.deep.equal([undefined, true])
      expect(body.query).to.equal('q')
      const access = (AIServiceCommand.prototype.execute as sinon.SinonStub).thisValues.find((c: any) => c.uri.endsWith('/chat/records/access')) as { body: string }
      expect(JSON.parse(access.body).knowledgeLimit, 'the token limit goes with the question').to.deep.equal(knowledgeLimit)
    })

    for (const [what, records] of [
      ['found a record outside the limit', { 'rec-ok': '{"name":"ok"}', 'rec-no': '{"name":"no"}' }],
      ['found nothing', {}],
    ] as const) {
      it(`is refused when the search ${what}: the token does not read its text either`, async () => {
        const { status, saved, asked } = await share(['rec-ok'], records)
        expect([status, saved, asked]).to.deep.equal([403, false, false])
      })
    }

    it('is refused when a hit is of a record that was deleted since, which only the hit still names', async () => {
      const { status, saved, asked } = await share(['rec-ok'], { 'rec-ok': '{"name":"ok"}' }, true, 'rec-gone')
      expect([status, saved, asked]).to.deep.equal([403, false, false])
    })

    it('answers that it cannot tell now when the check fails, and shares nothing', async () => {
      const { status, saved } = await share(null, { 'rec-ok': '{"name":"ok"}' })
      expect([status, saved]).to.deep.equal([503, false])
    })

    it('leaves a token without a limit as it was', async () => {
      const { status, saved } = await share(['rec-ok'], { 'rec-ok': '{"name":"ok"}', 'rec-no': '{"name":"no"}' }, false)
      expect([status, saved]).to.deep.equal([undefined, true])
    })
  })

  it('a search the viewer owns hides hit text and record entries for a record they lost', async () => {
    stubAccess(['rec-ok'])
    const bare = new Types.ObjectId()
    const search = { _id: 's1', userId: VIEWER, citationIds: [citation(CIT_OK, 'rec-ok', 'readable text'), citation(CIT_NO, 'rec-no', SECRET), bare, { content: 'no record here' }], records: { 'rec-ok': 'a', 'rec-no': SECRET } }
    sinon.stub(EnterpriseSemanticSearch, 'find').returns(chain([search]))
    const r = res()
    await getSearchById(appConfig)(req(VIEWER, { params: { searchId: SESSION } }), r, sinon.stub() as any)

    const out = r.json.firstCall.args[0][0]
    expect(out.citationIds[0].content).to.equal('readable text')
    expect(out.citationIds[1]).to.deep.equal({ redacted: true, reason: 'no_longer_accessible' })
    expect(String(out.citationIds[2])).to.equal(String(bare))
    expect(out.citationIds[3]).to.deep.equal({ content: 'no record here' })
    expect(out.records).to.deep.equal({ 'rec-ok': 'a' })
    expect(JSON.stringify(out)).to.not.contain(SECRET)
  })

  it('a search the viewer owns hides its hits as unconfirmed when the access check fails', async () => {
    stubAccess(null)
    const search = { _id: 's1', userId: VIEWER, citationIds: [citation(CIT_NO, 'rec-no', SECRET)], records: { 'rec-no': SECRET } }
    sinon.stub(EnterpriseSemanticSearch, 'find').returns(chain([search]))
    const r = res()
    await getSearchById(appConfig)(req(VIEWER, { params: { searchId: SESSION } }), r, sinon.stub() as any)

    const out = r.json.firstCall.args[0][0]
    expect(out.citationIds).to.deep.equal([{ redacted: true, reason: 'access_check_unavailable' }])
    expect(JSON.stringify(out)).to.not.contain(SECRET)
  })
})

const QUESTION = 'What were the quarterly numbers?'
const asked = () => ({ messageType: 'user_query', content: QUESTION })
const fetchAll = async (userId: string) => {
  const r = res()
  const next = sinon.stub()
  await getChat()(req(userId, { params: { conversationId: SESSION } }), r, next)
  sinon.assert.notCalled(next)
  const messages: any[] = r.json.firstCall.args[0].conversation.messages
  return { question: messages.find((m) => m.messageType === 'user_query'), answer: messages.find((m) => m.messageType === 'bot_response') }
}

describe('one read asks the access check about each id once', () => {
  afterEach(() => sinon.restore())

  it('two checks of one read side by side share the ids one of them is asking', async () => {
    const asked = stubAccess(['rec-a', 'rec-b'])
    const known = newReadable()
    const [first, second] = await Promise.all([
      readableRecordIds(appConfig, { userId: VIEWER, orgId: ORG }, ['rec-a', 'rec-b'], [], known),
      readableRecordIds(appConfig, { userId: VIEWER, orgId: ORG }, ['rec-b', 'rec-c'], [], known),
    ])
    expect(asked.flat().sort()).to.deep.equal(['rec-a', 'rec-b', 'rec-c'])
    for (const out of [first, second]) {
      expect(out.failed).to.equal(false)
      expect([...out.ids].sort()).to.deep.equal(['rec-a', 'rec-b'])
      expect(out.asked.has('i:rec-b')).to.equal(true)
    }
  })

  it('a check that waits on one that fails is unconfirmed too', async () => {
    stubAccess(null)
    const known = newReadable()
    const [, second] = await Promise.all([
      readableRecordIds(appConfig, { userId: VIEWER, orgId: ORG }, ['rec-a'], [], known),
      readableRecordIds(appConfig, { userId: VIEWER, orgId: ORG }, ['rec-a'], [], known),
    ])
    expect(second.failed).to.equal(true)
  })
})

describe('the run id of a question that is still being answered', () => {
  afterEach(() => sinon.restore())

  for (const [kind, extra, handler] of [['assistant chat', {}, getChat], ['agent chat', { agentKey: 'agent-1' }, getAgentChat]] as const) {
    it(`${kind}: its asker gets it, to stop the run after a reload; a reader of the shared chat does not`, async () => {
      stubAccess([])
      stubConversation([{ ...asked(), runId: 'live-run' }], undefined, extra)
      expect((await fetchConversation(OWNER, handler)).runId).to.equal('live-run')
      const read = await fetchConversation(VIEWER, handler)
      expect(read.content).to.equal(QUESTION)
      expect(read).to.not.have.property('runId')
    })
  }
})

describe("an answer that states what its own search read, without citing it (sourcesRead)", () => {
  afterEach(() => sinon.restore())
  // With an id, as every stored row has one.
  const uncited = { _id: 'abababababababababababab', messageType: 'bot_response', content: 'The code is CANARY-CODE-7Q2.', citations: [], sourcesRead: { recordIds: ['rec-private'], complete: true } }

  it('the chat read hides it from a reader who cannot open what the run read, and never returns the list', async () => {
    const calls = stubAccess(['rec-other'])
    stubConversation([asked(), uncited])
    const { answer: a } = await fetchAll(VIEWER)
    expect(a.answerHidden).to.not.equal(undefined)
    expect(JSON.stringify(a)).to.not.contain('CANARY-CODE-7Q2')
    expect(JSON.stringify(a)).to.not.contain('rec-private')
    expect(calls.flat()).to.include('rec-private')
  })

  it('a reader who can open it reads it; nobody is given the list', async () => {
    stubAccess(['rec-private'])
    stubConversation([asked(), uncited])
    pageReads([asked(), uncited])
    const { answer: a } = await fetchAll(VIEWER)
    expect(a.content).to.equal('The code is CANARY-CODE-7Q2.')
    expect(a).to.not.have.property('sourcesRead')
  })

  it('its asker reads it while they can open what the run read; one that names a source goes by that source', async () => {
    const calls = stubAccess(['rec-private'])
    stubConversation([asked(), uncited])
    expect((await fetchAll(OWNER)).answer.content).to.equal('The code is CANARY-CODE-7Q2.')
    expect(calls.flat()).to.include('rec-private')

    sinon.restore()
    stubAccess(['rec-ok'])
    stubConversation([asked(), uncited])
    const { answer: lost } = await fetchAll(OWNER)
    expect(lost.answerHidden).to.deep.equal({ redacted: true, reason: 'no_longer_accessible' })
    expect(JSON.stringify(lost)).to.not.include('CANARY-CODE-7Q2')

    sinon.restore()
    stubAccess(['rec-ok'])
    stubConversation([asked(), { ...uncited, citations: [{ citationId: citation(CIT_OK, 'rec-ok', 'readable text') }] }])
    expect((await fetchAll(OWNER)).answer.content).to.equal('The code is CANARY-CODE-7Q2.')
  })
})

describe('lost access hides the whole answer, for the owner too', () => {
  afterEach(() => sinon.restore())
  const lost = { redacted: true, reason: 'no_longer_accessible' }

  it('the owner\'s answer citing a record they lost is hidden whole; the question stays', async () => {
    stubAccess(['rec-ok', 'att-ok'])
    stubConversation([asked(), richAnswer()])
    const { question, answer: a } = await fetchAll(OWNER)

    expect(question.content).to.equal(QUESTION)
    expect(a.answerHidden).to.deep.equal(lost)
    expect(a.content).to.equal("This answer is hidden because it used a source you don't have access to, for example a connector or file whose sharing was changed. Ask your admin if you need it.")
    for (const k of ['citations', 'attachments', 'referenceData', 'followUpQuestions', 'reasoning', 'tools', 'parts']) expect(a[k], k).to.deep.equal([])
    const wire = JSON.stringify(a)
    for (const leaked of [SECRET, 'The answer', 'readable text', 'I looked at', 'And the budget', 'visible answer text', TOOL_TEXT, R_NO]) expect(wire).to.not.contain(leaked)
  })

  it('a mixed answer, one record readable and one not, is hidden whole', async () => {
    stubAccess(['rec-ok'])
    stubConversation([asked(), answer()])
    const { answer: a } = await fetchAll(OWNER)
    expect(a.answerHidden).to.deep.equal(lost)
    expect(JSON.stringify(a)).to.not.contain('readable text')
  })

  it('the owner\'s answer whose records are all readable is unchanged', async () => {
    stubAccess(['rec-ok', 'rec-no', 'att-ok', 'att-no'])
    stubConversation([asked(), answer()])
    const { answer: a } = await fetchAll(OWNER)

    expect(a.answerHidden).to.equal(undefined)
    expect(a.content).to.equal('The answer [1][2]')
    expect(a.citations[1].citationData.content).to.equal(SECRET)
    expect(a.attachments).to.have.length(2)
  })

  it('an answer naming no record is unchanged and costs no access check', async () => {
    const calls = stubAccess([])
    stubConversation([asked(), { messageType: 'bot_response', content: 'Plain answer', citations: [] }])
    const { answer: a } = await fetchAll(OWNER)
    expect(a.content).to.equal('Plain answer')
    expect(a.answerHidden).to.equal(undefined)
    expect(calls).to.have.length(0)
  })

  it('a shared viewer gets the whole answer hidden, not only its citations', async () => {
    stubAccess(['rec-ok', 'att-ok'])
    stubConversation([asked(), richAnswer()])
    const { answer: a } = await fetchAll(VIEWER)

    // Hidden from them as sources they can't open: only its asker had them, and lost them.
    expect(a.answerHidden).to.deep.equal(REDACTED)
    expect(JSON.stringify(a)).to.not.contain('The answer')
    expect(JSON.stringify(a)).to.not.contain('And the budget')
    expect(JSON.stringify(a)).to.not.contain('I looked at')
  })

  it('an access check that throws hides the answer as unconfirmed, never shows it', async () => {
    stubAccess(null)
    stubConversation([asked(), answer()])
    const { question, answer: a } = await fetchAll(OWNER)

    expect(question.content).to.equal(QUESTION)
    expect(a.answerHidden).to.deep.equal({ redacted: true, reason: 'access_check_unavailable' })
    expect(a.content).to.equal("We couldn't check your access to the sources this answer used, so it's hidden for now. Try again in a moment.")
    expect(JSON.stringify(a)).to.not.contain(SECRET)
    expect(JSON.stringify(a)).to.not.contain('The answer')
  })

  it('an archive list hides the owner\'s lost-access answer too', async () => {
    stubAccess(['rec-ok'])
    const archived = { _id: SESSION, title: 't', initiator: OWNER, userId: OWNER, updatedAt: new Date(), archivedBy: OWNER }
    sinon.stub(ChatSession, 'find').returns(chain([archived]))
    sinon.stub(ChatSession, 'countDocuments').resolves(1)
    sinon.stub(ChatSessionMessage, 'find').returns(chain([{ sessionId: SESSION, ...answer(), citations: [{ citationId: citation(CIT_NO, 'rec-no', SECRET) }], attachments: [] }]))
    const r = res()
    await listArchives()(req(OWNER), r, sinon.stub())
    const m = r.json.firstCall.args[0].conversations[0].messages[0]
    expect(m.answerHidden).to.deep.equal(lost)
    expect(JSON.stringify(m)).to.not.contain(SECRET)
  })

  it('an agent conversation hides the owner\'s lost-access answer too', async () => {
    stubAccess(['rec-ok'])
    sinon.stub(ProjectService, 'getAccessibleProjectIds').resolves([])
    sinon.stub(ProjectService, 'orgHasTeamMembers').resolves(false)
    sinon.stub(Users, 'find').returns(chain([]))
    sinon.stub(ChatSession, 'findOne').returns(chain({ _id: SESSION, orgId: ORG, title: 't', userId: OWNER, agentKey: 'agent-1', initiator: OWNER, status: 'complete' }))
    sinon.stub(ChatSession, 'find').returns(chain([]))
    sinon.stub(ChatSessionMessage, 'countDocuments').resolves(1)
    sinon.stub(ChatSessionMessage, 'find').returns(chain([answer()]))
    const r = res()
    const next = sinon.stub()
    await getAgentChat()(req(OWNER, { params: { conversationId: SESSION, agentKey: 'agent-1' } }), r, next)
    sinon.assert.notCalled(next)
    expect(r.json.firstCall.args[0].conversation.messages[0].answerHidden).to.deep.equal(lost)
  })

  it('the history sent to the model for a follow-up leaves out a hidden answer', async () => {
    stubAccess(['rec-ok'])
    sinon.stub(getConversationRepository(), 'listRedactedRecordIds').resolves([])
    sinon.stub(getConversationRepository(), 'listLabelledAnswers').callsFake(answersWithoutLabels)
    const memo = newReadable()
    const history = await historyForModel(appConfig, viewerOf(OWNER, ORG), [asked(), richAnswer(), { messageType: 'user_query', content: 'Repeat that answer' }] as any, memo, { agentKey: undefined, ownerId: OWNER })
    const sent = formatPreviousConversations(history as any, historyCardAccess(memo))

    expect(sent.map((m) => m.role)).to.deep.equal(['user_query', 'bot_response', 'user_query'])
    expect(sent[0]!.content).to.equal(QUESTION)
    expect(sent[1]!.content).to.equal('')
    const wire = JSON.stringify(sent)
    for (const leaked of [SECRET, 'The answer', TOOL_TEXT, R_NO, 'rec-no', 'att-no']) expect(wire).to.not.contain(leaked)
  })

  it('each history row carries its row, version and public mark; a row nobody marked public is not', () => {
    const sent = formatPreviousConversations([
      { ...asked(), _id: 'q1' },
      { ...answer(), _id: 'a1', labelVer: 'v1', _pub: true },
      { ...answer(), _id: 'a2', labelVer: 'v2' },
    ] as any, NO_RECORD_OPTIONS)
    expect(sent.map((m: any) => [m._ref, m._ver, m._pub])).to.deep.equal([
      ['q1', 'legacy', false],
      ['a1', 'v1', true],
      ['a2', 'v2', false],
    ])
  })

  it('the history keeps an answer whose records are all readable, as stored', async () => {
    stubAccess(['rec-ok', 'rec-no', 'att-ok', 'att-no'])
    const memo = newReadable()
    const history = await historyForModel(appConfig, viewerOf(OWNER, ORG), [asked(), answer()] as any, memo, { agentKey: undefined, ownerId: OWNER })
    expect(formatPreviousConversations(history as any, historyCardAccess(memo))[1]!.content).to.equal('The answer [1][2]')
  })

  it('the history of a follow-up hides the answer when the access check fails', async () => {
    stubAccess(null)
    const memo = newReadable()
    const history = await historyForModel(appConfig, viewerOf(OWNER, ORG), [asked(), answer()] as any, memo, { agentKey: undefined, ownerId: OWNER })
    expect(formatPreviousConversations(history as any, historyCardAccess(memo))[1]!.content).to.equal('')
  })
})

describe('a shared chat shows its viewers no reply to a question card', () => {
  afterEach(() => sinon.restore())
  const TITLE = 'Confidential merger memo'
  const rows = () => [
    { messageType: 'user_query', content: 'Summarise the plan', createdAt: new Date(1000) },
    { messageType: 'bot_response', content: 'Plan summary.', citations: [], answerChoices: { id: 'blk-1', label: 'Use another copy', options: [{ id: 'o1', recordId: 'rec-secret' }] }, createdAt: new Date(1001) },
    { messageType: 'user_query', content: `Use another copy: ${TITLE}`, answers: [{ questionUuid: 'blk-1', optionIds: ['o1'] }], createdAt: new Date(1002) },
    { messageType: 'bot_response', content: 'Re-answered.', citations: [], createdAt: new Date(1003) },
  ]
  const fetchAll = async (userId: string) => {
    const r = res()
    await getChat()(req(userId, { params: { conversationId: SESSION } }), r, sinon.stub() as any)
    return r.json.firstCall.args[0].conversation.messages as any[]
  }

  it('hides the text and ids of a reply that names a saved card, whatever its text starts with', async () => {
    stubAccess([])
    stubConversation(rows())
    const view = await fetchAll(VIEWER)
    expect(view[2].content).to.equal('Answered a question from the assistant.')
    expect(view[2]).to.not.have.property('answers')
    expect(JSON.stringify(view)).to.not.contain(TITLE)
    expect(JSON.stringify(view)).to.not.contain('rec-secret')
    expect(view[0].content).to.equal('Summarise the plan')
  })

  it('shows the owner the reply with its ids', async () => {
    stubAccess(['rec-secret'])
    stubConversation(rows())
    const view = await fetchAll(OWNER)
    // A pick from a block of records reads as its ids say, in the neutral form, as a reply to a card of records does.
    expect(view[2].content).to.equal(`User selections:\n1. "${RECORD_CHOICE_QUESTION}" → Option 1`)
    expect(view[2].answers).to.deep.equal([{ questionUuid: 'blk-1', optionIds: ['o1'] }])
  })
})

describe('a hidden answer takes its turn with it; web links are not records', () => {
  afterEach(() => sinon.restore())
  const lost = { redacted: true, reason: 'no_longer_accessible' }
  /** An answer whose run read nothing and was given no earlier answer. */
  const READ_NOTHING = { sourcesRead: { recordIds: [], complete: true }, sourcesGiven: { recordIds: [], complete: true } }
  const at = (i: number) => ({ createdAt: new Date(1000 + i) })
  const card = (i: number) => ({ messageType: 'tool_call', content: SECRET, tools: [{ toolName: 'ask_user_question', toolResult: { questions: [{ question: SECRET }] } }], ...at(i) })
  const fetchRows = async (userId: string) => {
    const r = res()
    await getChat()(req(userId, { params: { conversationId: SESSION } }), r, sinon.stub())
    return r.json.firstCall.args[0].conversation.messages as any[]
  }

  it('tool_call rows after a hidden answer are hidden; rows of the next turn are not', async () => {
    stubAccess(['rec-ok', 'att-ok'])
    stubConversation([
      { messageType: 'user_query', content: QUESTION, ...at(0) },
      { ...answer(), ...at(1) },
      card(2),
      { messageType: 'user_query', content: 'User selections: A', ...at(3) },
      card(4),
      { messageType: 'user_query', content: 'Next question', ...at(5) },
      { messageType: 'bot_response', content: 'Plain answer', citations: [], ...READ_NOTHING, ...at(6) },
      { messageType: 'tool_call', content: 'kept card', tools: [{ toolName: 'ask_user_question', toolResult: 'kept' }], ...at(7) },
    ])
    const rows = await fetchRows(OWNER)

    expect(rows[2].answerHidden).to.deep.equal(lost)
    expect(rows[4].answerHidden).to.deep.equal(lost)
    expect(rows[3].content).to.equal('User selections: A')
    expect(JSON.stringify([rows[2], rows[4]])).to.not.contain(SECRET)
    expect(rows[7].content).to.equal('kept card')
    expect(rows[7].answerHidden).to.equal(undefined)
  })

  it('a page that starts with the tool_call rows of an answer on the page before hides them too', async () => {
    stubAccess(['rec-ok', 'att-ok'])
    const rows = [
      { messageType: 'user_query', content: QUESTION, ...at(0) },
      { ...answer(), ...at(1) },
      card(2),
      card(3),
    ]
    stubConversation(rows)
    // Two rows a page: the second page holds only the card rows, the answer is on the first.
    pageReads(rows)
    const r = res()
    await getChat()(req(OWNER, { params: { conversationId: SESSION }, query: { page: '1', limit: '2' } }), r, sinon.stub())
    const page = r.json.firstCall.args[0].conversation.messages as any[]

    expect(page.map((m) => m.messageType)).to.deep.equal(['tool_call', 'tool_call'])
    for (const m of page) expect(m.answerHidden).to.deep.equal(lost)
    expect(JSON.stringify(page)).to.not.contain(SECRET)
  })

  describe("with an edition's row filter, the rows before a page are read with the same filter", () => {
    const LEFT_OUT = 'row-the-edition-leaves-out'
    afterEach(() => {
      useConversationExtensions(undefined)
    })

    for (const [route, handler, kind] of [
      ['a chat', getChat, {}],
      ['an agent chat', getAgentChat, { agentKey: 'agent-1' }],
    ] as const) {
      it(`${route}: a page that starts with a card of a hidden answer hides it, not judged by the filtered-out turn before`, async () => {
        stubAccess(['rec-ok', 'att-ok'])
        // Stored order. The edition gives the reader none of the first turn, so the reader's rows are the hidden
        // answer's turn alone: its question, the answer, and its card.
        const rows = [
          { messageType: 'user_query', content: LEFT_OUT, ...at(0) },
          { messageType: 'bot_response', content: LEFT_OUT, citations: [], ...at(1) },
          { messageType: 'user_query', content: QUESTION, ...at(2) },
          { ...answer(), ...at(3) },
          card(4),
        ]
        useConversationExtensions({
          details: { ...conversationExtensions().details, rowFilter: async () => ({ content: { $ne: LEFT_OUT } }) },
        })
        stubConversation(rows, undefined, kind)
        const filtered = (filter: unknown) =>
          placed(rows, filter).filter((m) => m.content !== LEFT_OUT || !JSON.stringify(filter ?? {}).includes(LEFT_OUT))
        ;(ChatSessionMessage.countDocuments as sinon.SinonStub).callsFake(async (filter: unknown) => filtered(filter).length)
        ;(ChatSessionMessage.find as sinon.SinonStub).callsFake((filter: unknown) => {
          let order = 1
          let skip = 0
          let limit: number | undefined
          const q: any = chain(undefined)
          q.sort = sinon.stub().callsFake((by: { seq: number }) => ((order = by.seq), q))
          q.skip = sinon.stub().callsFake((n: number) => ((skip = n), q))
          q.limit = sinon.stub().callsFake((n: number) => ((limit = n), q))
          const value = () => {
            const kept = order === -1 ? [...filtered(filter)].reverse() : filtered(filter)
            return kept.slice(skip, limit === undefined ? undefined : skip + limit).map((m) => ({ ...m }))
          }
          q.exec = sinon.stub().callsFake(async () => value())
          q.then = (ok: (v: unknown) => unknown, bad?: (e: unknown) => unknown) => Promise.resolve(value()).then(ok, bad)
          return q
        })
        // One row a page: the first page holds only the card; its answer is on the page before.
        const r = res()
        const next = sinon.stub()
        const params = { conversationId: SESSION, ...('agentKey' in kind && { agentKey: kind.agentKey }) }
        await handler()(req(OWNER, { params, query: { page: '1', limit: '1' } }), r, next)
        sinon.assert.notCalled(next)
        const page = r.json.firstCall.args[0].conversation.messages as any[]

        expect(page.map((m) => m.messageType)).to.deep.equal(['tool_call'])
        expect(page[0].answerHidden).to.deep.equal(lost)
        expect(JSON.stringify(page)).to.not.contain(SECRET)
      })
    }
  })

  const pageOf = async (userId: string, rows: any[], query: Record<string, string>) => {
    stubConversation(rows)
    pageReads(rows)
    const r = res()
    await getChat()(req(userId, { params: { conversationId: SESSION }, query }), r, sinon.stub())
    return r.json.firstCall.args[0].conversation.messages as any[]
  }

  it("a service agent's answer from a file of an earlier question shows on a page without that question, while its asker can open the file", async () => {
    // What the agent can open is none of the asker's file, on every page.
    const seen = async (readable: string[], query: Record<string, string>) => {
      sinon.restore()
      sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
        const body = this.body ? JSON.parse(this.body) : {}
        const agent = body.agentKey === undefined ? {} : { agentKey: body.agentKey }
        return { statusCode: 200, data: { ...agent, accessible: body.agentKey === undefined ? readable : [], accessibleUrls: [], unmatchedUrls: [] }, msg: '' } as any
      })
      const read = { ...READ_NOTHING, sourcesRead: { recordIds: ['att-ok'], complete: true, asAgent: true } }
      const rows = [
        { messageType: 'user_query', content: QUESTION, attachments: [{ recordId: 'att-ok', recordName: 'ok.pdf' }], ...at(0) },
        { messageType: 'bot_response', content: 'First', citations: [], ...read, ...at(1) },
        { messageType: 'user_query', content: 'And now?', ...at(2) },
        { messageType: 'bot_response', content: 'Second', citations: [], ...read, ...at(3) },
      ]
      stubConversation(rows, undefined, { agentKey: 'agent-1' })
      pageReads(rows)
      const r = res()
      await getAgentChat()(req(OWNER, { params: { conversationId: SESSION, agentKey: 'agent-1' }, query }), r, sinon.stub())
      const page = r.json.firstCall.args[0].conversation.messages as any[]
      return page.filter((m) => m.messageType === 'bot_response').map((m) => m.answerHidden ?? m.content)
    }
    const newest = { page: '1', limit: '2' }
    expect(await seen(['att-ok'], {})).to.deep.equal(['First', 'Second'])
    expect(await seen(['att-ok'], newest)).to.deep.equal(['Second'])
    expect(await seen([], {})).to.deep.equal([lost, lost])
    expect(await seen([], newest)).to.deep.equal([lost])
  })

  it("a page judges an answer that can't say what it was given together with the answers before it; its asker's view stays", async () => {
    const said = (memories?: boolean) => ({ recordIds: [], complete: true, ...(memories !== undefined && { memories }) })
    const idOf = (i: number) => `f0000000000000000000000${i}`
    const turn = (i: number, content: string, lists: object) => [
      { _id: idOf(i), messageType: 'user_query', content: QUESTION, ...at(i) },
      { _id: idOf(i + 1), messageType: 'bot_response', content, citations: [], requestedBy: OWNER, ...lists, ...at(i + 1) },
    ]
    const rows = [
      ...turn(0, 'With a memory', { sourcesRead: said(true), sourcesGiven: said(false) }),
      ...turn(2, 'Older', { sourcesRead: said(), sourcesGiven: said() }),
      ...turn(4, 'Newer', { sourcesRead: said(false), sourcesGiven: said(false) }),
    ]
    for (const [who, shown] of [[OWNER, ['With a memory', 'Older', 'Newer']], [VIEWER, ['Newer']]] as const) {
      sinon.restore()
      stubAccess([])
      const page = await pageOf(who, rows, {})
      expect(page.filter((m) => m.messageType === 'bot_response' && m.answerHidden === undefined).map((m) => m.content), who).to.deep.equal(shown)
    }
  })

  it('a card saved before its answer (the live order) is hidden with it, in the fetch and in the model history', async () => {
    stubAccess(['rec-ok', 'att-ok'])
    const rows = [{ messageType: 'user_query', content: QUESTION, ...at(0) }, card(1), { ...answer(), ...at(2) }]
    stubConversation(rows)
    const shown = await fetchRows(OWNER)
    expect(shown[1].answerHidden).to.deep.equal(lost)
    expect(JSON.stringify(shown)).to.not.contain(SECRET)

    const memo = newReadable()
    const history = await historyForModel(appConfig, viewerOf(OWNER, ORG), rows.map((m) => ({ ...m })) as any, memo, { agentKey: undefined, ownerId: OWNER })
    expect(JSON.stringify(formatPreviousConversations(history as any, historyCardAccess(memo)))).to.not.contain(SECRET)
  })

  it('an answer stored as a classified failure (type error) is hidden like any answer', async () => {
    stubAccess(['rec-ok', 'att-ok'])
    stubConversation([{ messageType: 'user_query', content: QUESTION, ...at(0) }, { ...answer(), messageType: 'error', ...at(1) }])
    const rows = await fetchRows(OWNER)
    expect(rows[1].answerHidden).to.deep.equal(lost)
    expect(JSON.stringify(rows[1])).to.not.contain(SECRET)
  })

  it('an approval answer continues its turn: the question\'s file counts for the continuation', async () => {
    stubAccess(['att-ok'])
    stubConversation([
      { messageType: 'user_query', content: QUESTION, attachments: [{ recordId: 'att-no', recordName: 'x.pdf' }], ...at(0) },
      { messageType: 'bot_response', content: 'first', citations: [], ...at(1) },
      { messageType: 'user_query', content: 'Tool approval: allow', ...at(2) },
      { messageType: 'bot_response', content: SECRET, status: 'stopped', citations: [], ...at(3) },
    ])
    const rows = await fetchRows(OWNER)
    expect(rows[1].answerHidden).to.deep.equal(lost)
    expect(rows[3].answerHidden).to.deep.equal(lost)
    expect(JSON.stringify(rows[3])).to.not.contain(SECRET)
  })

  it('a card reply\'s own file is checked and counts for the turn\'s answer', async () => {
    stubAccess(['att-ok'])
    stubConversation([
      { messageType: 'user_query', content: QUESTION, ...at(0) },
      { messageType: 'user_query', content: 'User selections: A', attachments: [{ recordId: 'att-no', recordName: 'y.pdf' }], ...at(1) },
      { messageType: 'bot_response', content: SECRET, status: 'stopped', citations: [], ...at(2) },
    ])
    const rows = await fetchRows(OWNER)
    expect(rows[2].answerHidden).to.deep.equal(lost)
    expect(JSON.stringify(rows[2])).to.not.contain(SECRET)
  })

  it('a stopped answer is hidden when the question\'s own file or filter is lost', async () => {
    stubAccess(['att-ok'])
    stubConversation([
      { messageType: 'user_query', content: QUESTION, attachments: [{ recordId: 'att-no', recordName: 'x.pdf' }], ...at(0) },
      { messageType: 'bot_response', content: SECRET, status: 'stopped', citations: [], ...at(1) },
    ])
    const rows = await fetchRows(OWNER)
    expect(rows[1].answerHidden).to.deep.equal(lost)
    expect(JSON.stringify(rows[1])).to.not.contain(SECRET)
  })

  it('a page that starts with a User selections row and a card reads back to the question', async () => {
    stubAccess(['rec-ok', 'att-ok'])
    const page = await pageOf(OWNER, [
      { messageType: 'user_query', content: QUESTION, ...at(0) },
      { ...answer(), ...at(1) },
      { messageType: 'user_query', content: 'User selections: A', ...at(2) },
      card(3),
    ], { page: '1', limit: '2' })
    expect(page[1].answerHidden).to.deep.equal(lost)
    expect(JSON.stringify(page)).to.not.contain(SECRET)
  })

  it('a removed row is never taken for the question that decides a page', async () => {
    stubAccess(['rec-ok', 'att-ok'])
    await pageOf(OWNER, [
      { messageType: 'user_query', content: QUESTION, ...at(0) },
      { ...answer(), ...at(1) },
      { messageType: 'user_query', content: 'User selections: A', ...at(2) },
      card(3),
    ], { page: '1', limit: '2' })
    const reads = (ChatSessionMessage.find as sinon.SinonStub).getCalls()
    expect(reads.length, 'the page and the rows before it').to.be.at.least(2)
    for (const call of reads) expect(call.args[0]).to.deep.include({ removedAt: { $exists: false } })
  })

  it('a page that ends on a card whose answer is on the next page hides the card', async () => {
    stubAccess(['rec-ok', 'att-ok'])
    const page = await pageOf(OWNER, [
      { messageType: 'user_query', content: QUESTION, ...at(0) },
      card(1),
      { ...answer(), ...at(2) },
      { messageType: 'user_query', content: 'Next', ...at(3) },
    ], { page: '2', limit: '2' })
    expect(page.map((m) => m.messageType)).to.deep.equal(['user_query', 'tool_call'])
    expect(page[1].answerHidden).to.deep.equal(lost)
    expect(JSON.stringify(page)).to.not.contain(SECRET)
  })

  it('a turn longer than one read step is still found; one longer than the cap is hidden as unconfirmed', async () => {
    stubAccess(['rec-ok', 'att-ok'])
    // The live order: the question, its cards, then the answer.
    const turn = (cards: number, answerRow: any) => [
      { messageType: 'user_query', content: QUESTION, ...at(0) },
      ...Array.from({ length: cards }, (_, i) => card(1 + i)),
      { ...answerRow, ...at(1 + cards) },
    ]
    const lostAnswer = answer()
    const long = await pageOf(OWNER, turn(60, lostAnswer), { page: '1', limit: '2' })
    expect(long.map((m) => m.answerHidden)).to.deep.equal([lost, lost])
    sinon.restore()

    // A stopped answer names no record, so only the unknown turn can hide it.
    stubAccess(['rec-ok', 'att-ok'])
    const stopped = { messageType: 'bot_response', content: SECRET, status: 'stopped', citations: [] }
    const huge = await pageOf(OWNER, turn(700, stopped), { page: '1', limit: '2' })
    const unconfirmed = { redacted: true, reason: 'access_check_unavailable' }
    expect(huge.map((m) => m.answerHidden)).to.deep.equal([unconfirmed, unconfirmed])
    expect(JSON.stringify(huge)).to.not.contain(SECRET)
  })

  it('an answer at the end of a page whose turn runs on past the cap is hidden as unconfirmed', async () => {
    stubAccess(['rec-ok', 'att-ok'])
    const stopped = { messageType: 'bot_response', content: SECRET, status: 'stopped', citations: [] }
    const rows = [
      { messageType: 'user_query', content: QUESTION, ...at(0) },
      { ...stopped, ...at(1) },
      ...Array.from({ length: 700 }, (_, i) => card(2 + i)),
    ]
    const oldest = await pageOf(OWNER, rows, { page: '351', limit: '2' })
    expect(oldest.map((m) => m.messageType)).to.deep.equal(['user_query', 'bot_response'])
    expect(oldest[1].answerHidden).to.deep.equal({ redacted: true, reason: 'access_check_unavailable' })
    expect(JSON.stringify(oldest)).to.not.contain(SECRET)
  })

  describe('an answer naming no record, when the access check cannot answer', () => {
    const unconfirmed = { redacted: true, reason: 'access_check_unavailable' }
    const rows = () => [
      { messageType: 'user_query', content: QUESTION },
      answer(),
      { messageType: 'user_query', content: 'And in plain words?' },
      { messageType: 'bot_response', content: SECRET, citations: [], ...READ_NOTHING },
    ]

    it('is withheld from a shared viewer', async () => {
      stubAccess(null)
      const out: any[] = await redactMessagesFor(appConfig, viewerOf(VIEWER, ORG), rows() as any, () => OWNER)
      expect(out[1].answerHidden).to.deep.equal(unconfirmed)
      expect(out[3].answerHidden).to.deep.equal(unconfirmed)
      expect(out[2].content, 'the question stays').to.equal('And in plain words?')
      expect(JSON.stringify(out)).to.not.contain(SECRET)
    })

    it('stays for the owner', async () => {
      stubAccess(null)
      const out: any[] = await redactMessagesFor(appConfig, viewerOf(OWNER, ORG), rows() as any, () => OWNER)
      expect(out[1].answerHidden).to.deep.equal(unconfirmed)
      expect(out[3].answerHidden).to.equal(undefined)
      expect(out[3].content).to.equal(SECRET)
    })

    it('stays for a shared viewer when the check answers', async () => {
      stubAccess(['rec-ok', 'rec-no', 'att-ok', 'att-no'])
      const out: any[] = await redactMessagesFor(appConfig, viewerOf(VIEWER, ORG), rows() as any, () => OWNER)
      expect(out[1].answerHidden).to.equal(undefined)
      expect(out[3].answerHidden).to.equal(undefined)
      expect(out[3].content).to.equal(SECRET)
    })
  })

  it('a record already known to be denied hides a fresh answer even when a new record could not be checked', async () => {
    stubAccess(null)
    const memo = newReadable()
    memo.asked.add('i:att-no')
    const fresh = { _id: 'f', messageType: 'bot_response', content: 'x', attachments: [{ recordId: 'att-no' }, { recordId: 'att-new' }] }
    const out: any[] = await redactMessagesFor(appConfig, viewerOf(OWNER, ORG), [fresh] as any, () => OWNER, { known: memo, fresh: () => true })
    expect(out[0].answerHidden).to.deep.equal(lost)
  })

  it('a web citation whose address matches no record keeps the answer; a citation with no row hides it', async () => {
    stubAccess([], ['https://example.com/page'])
    stubConversation([{ messageType: 'bot_response', content: 'Web answer', citations: [{ citationId: { _id: 'c', content: 'x', metadata: { webUrl: 'https://example.com/page' } } }] }])
    const [m] = await fetchRows(OWNER)
    expect(m.content).to.equal('Web answer')
  })

  it('hides a turn\'s tool rows whatever order the client sorts the page in', async () => {
    stubAccess(['rec-ok', 'att-ok'])
    stubConversation([
      { messageType: 'user_query', content: QUESTION, ...at(0) },
      { ...answer(), ...at(1) },
      card(2),
      { messageType: 'user_query', content: 'Next question', ...at(3) },
      { messageType: 'bot_response', content: 'Plain answer', citations: [], ...READ_NOTHING, ...at(4) },
      { messageType: 'tool_call', content: 'kept card', tools: [{ toolName: 'ask_user_question', toolResult: 'kept' }], ...at(5) },
    ])
    const r = res()
    await getChat()(req(OWNER, { params: { conversationId: SESSION }, query: { sortBy: 'messageType' } }), r, sinon.stub())
    const rows = r.json.firstCall.args[0].conversation.messages as any[]

    // Sorted by type the plain answer comes between the lost answer and its card.
    expect(rows.map((m) => m.messageType)).to.deep.equal(['bot_response', 'bot_response', 'tool_call', 'tool_call', 'user_query', 'user_query'])
    const secretCard = rows.find((m) => m._id === undefined && m.answerHidden !== undefined && m.messageType === 'tool_call')
    expect(secretCard, 'the card of the lost answer is hidden').to.not.equal(undefined)
    expect(JSON.stringify(rows)).to.not.contain(SECRET)
    expect(rows.find((m) => m.content === 'kept card')).to.not.equal(undefined)
  })

  it('tool_call rows are hidden as unconfirmed when the check cannot answer', async () => {
    stubAccess(null)
    stubConversation([{ messageType: 'user_query', content: QUESTION, ...at(0) }, { ...answer(), ...at(1) }, card(2)])
    const rows = await fetchRows(OWNER)
    expect(rows[2].answerHidden).to.deep.equal({ redacted: true, reason: 'access_check_unavailable' })
    expect(JSON.stringify(rows[2])).to.not.contain(SECRET)
  })

  // As web search stores them: the page address is also the citation's recordId.
  const PAGE = 'https://news.example.com/markets'
  const LINK = `${PAGE}#:~:text=stocks`
  const webSearchCitation = () => ({
    citationId: { _id: 'cw', content: 'page text', metadata: { recordId: PAGE, webUrl: LINK, origin: 'WEB_SEARCH', connector: 'WEB', recordType: 'WEBPAGE' } },
  })

  it('a web search citation is checked by its address, not as a record, and keeps the answer', async () => {
    const asked = stubAccess([], [PAGE])
    stubConversation([{ messageType: 'bot_response', content: 'Market week', citations: [webSearchCitation()] }])
    const [m] = await fetchRows(OWNER)
    expect(m.content).to.equal('Market week')
    expect(m.answerHidden).to.equal(undefined)
    expect(asked.flat()).to.not.include(PAGE)
    // The page address is checked; the link with its text fragment is only shown.
    expect(askedUrls).to.include(PAGE)
    expect(askedUrls).to.not.include(LINK)
  })

  it('a shared viewer sees a web search citation of a public page, not a placeholder', async () => {
    stubAccess([], [PAGE])
    stubPeerConversation([{ messageType: 'bot_response', content: 'Market week', citations: [webSearchCitation()] }])
    const m = await fetchConversation(VIEWER)
    expect(m.citations[0].citationData.metadata.webUrl).to.equal(LINK)
  })

  it('a web search citation at the address of a record the reader cannot read still hides the answer', async () => {
    // Only the fragment link is unmatched: the page address is where an unreadable record is stored.
    stubAccess([], [LINK])
    stubConversation([{ messageType: 'bot_response', content: SECRET, citations: [webSearchCitation()] }])
    const [m] = await fetchRows(OWNER)
    expect(m.answerHidden).to.deep.equal(lost)
    expect(JSON.stringify(m)).to.not.contain(SECRET)
  })

  it('a web-search answer whose link matches no record stays visible', async () => {
    stubAccess([], ['https://example.com/page'])
    stubConversation([{ messageType: 'bot_response', content: 'From the web', citations: [], referenceData: [{ name: 'Example', webUrl: 'https://example.com/page' }] }])
    const [m] = await fetchRows(OWNER)
    expect(m.content).to.equal('From the web')
    expect(m.answerHidden).to.equal(undefined)
  })

  it('a link that resolves to a record the viewer cannot read hides the answer', async () => {
    stubAccess([], [])
    stubConversation([{ messageType: 'bot_response', content: 'From a page', citations: [], referenceData: [{ name: 'Wiki', webUrl: 'https://wiki/page' }] }])
    const [m] = await fetchRows(OWNER)
    expect(m.answerHidden).to.deep.equal(lost)
  })

  it('a just-streamed answer is never replaced by the unconfirmed notice, an earlier one is', async () => {
    stubAccess(null)
    const fresh = { _id: 'fresh-id', messageType: 'bot_response', content: 'Fresh answer', attachments: [{ recordId: 'att-new' }] }
    const old = { _id: 'old-id', messageType: 'bot_response', content: 'Old answer', attachments: [{ recordId: 'att-old' }] }
    const out: any = await redactConversationFor(appConfig, viewerOf(OWNER, ORG), { messages: [old, fresh] }, { freshIds: ['fresh-id'] })

    expect(out.messages[0].answerHidden).to.deep.equal({ redacted: true, reason: 'access_check_unavailable' })
    expect(out.messages[1].content).to.equal('Fresh answer')
    expect(out.messages[1].answerHidden).to.equal(undefined)
  })

  it('a shared viewer sees a web reference as it is, and an unreadable record\'s link as hidden', async () => {
    stubAccess([], ['https://example.com/page'])
    stubConversation([{ messageType: 'user_query', content: QUESTION, referenceData: [{ name: 'Example', webUrl: 'https://example.com/page' }, { name: SECRET, webUrl: 'https://wiki/page' }] }])
    const m = await fetchConversation(VIEWER)
    expect(m.referenceData[0].name).to.equal('Example')
    expect(m.referenceData[1]).to.deep.equal({ redacted: true, reason: 'no_access', name: 'Restricted source' })
  })

  it('records the history check settled are not asked about again for the final conversation', async () => {
    const asked = stubAccess(['rec-ok', 'att-ok'])
    const memo = newReadable()
    const viewer = viewerOf(OWNER, ORG)
    const stored: any[] = [asked_(), answer()]
    await historyForModel(appConfig, viewer, stored, memo, { agentKey: undefined, ownerId: viewer.userId })
    const fresh = { messageType: 'bot_response', content: 'new', citations: [], attachments: [{ recordId: 'att-new' }] }
    await redactMessagesFor(appConfig, viewer, [...stored, fresh] as any, () => OWNER, { known: memo })

    expect(asked.flat().sort()).to.deep.equal(['att-new', 'att-no', 'att-ok', 'rec-no', 'rec-ok'])
  })
})
const asked_ = () => ({ messageType: 'user_query', content: QUESTION })

/**
 * Web search and repository citations are stored with the page's address as their `recordId` and the cited
 * text fragment on their `webUrl` (`citations.py`). That address is no record key: put to the record check it
 * can only come back unreadable, which hid every web-search answer from its own author.
 */
describe('a web page a search cited is judged by its address, never as a lost record', () => {
  afterEach(() => sinon.restore())
  const lost = { redacted: true, reason: 'no_longer_accessible' }
  const PAGE = 'https://docs.example.com/introduction'
  const REPO_FILE = 'https://github.com/example/project/blob/main/README.md'
  const KB = '3f887d90-6f49-47b8-8c58-5529961c5c89'
  const webDoc = (id: string, page: string, repository = false) => ({
    _id: id,
    content: 'public page text',
    chunkIndex: 1,
    citationType: repository ? 'web|repository' : 'web|url',
    metadata: {
      recordId: page,
      recordName: 'Introduction',
      webUrl: `${page}#:~:text=What%20is%20it`,
      origin: repository ? 'REPOSITORY' : 'WEB_SEARCH',
      connector: repository ? 'REPOSITORY' : 'WEB',
      recordType: 'WEBPAGE',
      ...(repository ? { sourceKind: 'web' } : {}),
      orgId: ORG,
    },
  })
  const kbDoc = (id: string, recordId: string) => ({
    _id: id,
    content: 'kb text',
    chunkIndex: 2,
    citationType: 'vectordb|document',
    metadata: { recordId, recordName: 'product-faq', webUrl: `/record/${recordId}`, origin: 'UPLOAD', connector: 'KB', orgId: ORG },
  })
  const WEB_ID = '6b00c718a53f2cf3416f6d01'
  const REPO_ID = '6b00c718a53f2cf3416f6d02'
  const KB_ID = '6b00c718a53f2cf3416f6d03'
  /** As the chat stores a run's answer: citations are bare ids of `citations` rows. */
  const storedAnswer = () => ({
    messageType: 'bot_response',
    content: 'Compared from the web and the FAQ [1][2][3]',
    citations: [{ citationId: WEB_ID }, { citationId: REPO_ID }, { citationId: KB_ID }],
  })
  const stubCitationRows = (kbRecord = KB) =>
    sinon.stub(Citation, 'find').returns(chain([webDoc(WEB_ID, PAGE), webDoc(REPO_ID, REPO_FILE, true), kbDoc(KB_ID, kbRecord)]))

  it('the owner keeps an answer citing web pages, a repository file and a record they can read', async () => {
    const asked = stubAccess([KB], [PAGE, REPO_FILE])
    stubConversation([asked_(), storedAnswer()])
    stubCitationRows()
    const { answer: a } = await fetchAll(OWNER)

    expect(a.answerHidden).to.equal(undefined)
    expect(a.content).to.equal('Compared from the web and the FAQ [1][2][3]')
    // Only the record is put to the record check; each page goes by its address, without the cited fragment.
    expect(asked.flat()).to.deep.equal([KB])
    expect(askedUrls.sort()).to.deep.equal([REPO_FILE, PAGE].sort())
  })

  it('the same answer is still hidden when the record it cited is lost', async () => {
    stubAccess([], [PAGE, REPO_FILE])
    stubConversation([asked_(), storedAnswer()])
    stubCitationRows()
    const { answer: a } = await fetchAll(OWNER)
    expect(a.answerHidden).to.deep.equal(lost)
    expect(JSON.stringify(a)).to.not.contain('Compared from the web')
  })

  it('a cited page whose address is a record the reader cannot read hides the answer', async () => {
    stubAccess([KB], [REPO_FILE])
    stubConversation([asked_(), storedAnswer()])
    stubCitationRows()
    const { answer: a } = await fetchAll(OWNER)
    expect(a.answerHidden).to.deep.equal(lost)
  })

  it('a shared viewer keeps the answer and sees the web citations; an unreadable record is withheld on a question', async () => {
    stubAccess([KB], [PAGE, REPO_FILE])
    stubConversation([asked_(), { ...storedAnswer(), citations: [{ citationId: webDoc(WEB_ID, PAGE) }, { citationId: kbDoc(KB_ID, KB) }] }])
    const { answer: a } = await fetchAll(VIEWER)
    expect(a.answerHidden).to.equal(undefined)
    expect(a.citations[0].citationData.metadata.recordId).to.equal(PAGE)
    expect(a.citations[1].citationData.metadata.recordId).to.equal(KB)

    sinon.restore()
    stubAccess([], [PAGE])
    stubPeerConversation([{ content: 'q', citations: [{ citationId: webDoc(WEB_ID, PAGE) }, { citationId: kbDoc(KB_ID, R_NO) }] }])
    const m = await fetchConversation(VIEWER)
    expect(m.citations[0].citationData.metadata.recordId).to.equal(PAGE)
    expect(m.citations[1]).to.deep.equal(withheld(1, 2))
  })

  it('where the harness decided the citations, a web page is shown when its address names no record, hidden when it names one', async () => {
    stubAccess([], [PAGE])
    const decided = {
      messageType: 'bot_response',
      content: 'Harness answer [1][2]',
      citations: [{ citationId: webDoc(WEB_ID, PAGE) }, { citationId: webDoc(REPO_ID, REPO_FILE, true) }],
    }
    const out: any[] = await redactMessagesFor(appConfig, viewerOf(VIEWER, ORG), [{ messageType: 'user_query', content: QUESTION }, decided] as any, () => OWNER, {
      citationsDecided: () => true,
    })
    // The repository file's address is a record the viewer cannot read: the answer goes, as any lost record's does.
    expect(out[1].answerHidden).to.deep.equal(lost)

    sinon.restore()
    stubAccess([], [PAGE, REPO_FILE])
    const shown: any[] = await redactMessagesFor(appConfig, viewerOf(VIEWER, ORG), [{ messageType: 'user_query', content: QUESTION }, decided] as any, () => OWNER, {
      citationsDecided: () => true,
    })
    expect(shown[1].answerHidden).to.equal(undefined)
    expect(shown[1].citations.map((c: any) => c.citationId.metadata.recordId)).to.deep.equal([PAGE, REPO_FILE])
  })

  it('the model history of a follow-up and the conversation a turn ends with keep the web answer', async () => {
    stubAccess([KB], [PAGE, REPO_FILE])
    const viewer = viewerOf(OWNER, ORG)
    const stored: any[] = [asked_(), { ...storedAnswer(), citations: [{ citationId: webDoc(WEB_ID, PAGE) }, { citationId: kbDoc(KB_ID, KB) }] }]
    const history = await historyForModel(appConfig, viewer, stored, undefined, { agentKey: undefined, ownerId: viewer.userId })
    expect(history[1].content).to.equal('Compared from the web and the FAQ [1][2][3]')
    const final: any = await redactConversationFor(appConfig, viewer, { messages: stored })
    expect(final.messages[1].answerHidden).to.equal(undefined)
  })
})

describe("a viewer never sees another person's reasoning or tool steps", () => {
  afterEach(() => sinon.restore())
  const ALL = ['rec-ok', 'rec-no', 'att-ok', 'att-no', R_OK, R_NO, 'app-ok-not-checked', 'https://x/ok', SECRET_URL]
  const unconfirmed = { redacted: true, reason: 'access_check_unavailable' }
  const COLLABORATOR = '999999999999999999999999'
  const HIDDEN = [TOOL_TEXT, 'thinking prose', 'I looked at the pages', 'narration between steps']
  // Behind the guard the route mounts, as every read of this file runs.
  const fetchRows = async (userId: string) => {
    const r = res()
    const next = sinon.stub()
    await getChat()(req(userId, { params: { conversationId: SESSION } }), r, next)
    sinon.assert.notCalled(next)
    return r.json.firstCall.args[0].conversation.messages as any[]
  }

  it('an answer whose every source is readable stays, without reasoning or tool steps', async () => {
    stubAccess(ALL)
    stubConversation([{ ...richAnswer(), notFound: { subject: 'x', hits: 0, line: 'l', near: [TOOL_TEXT] } }])
    const message = await fetchConversation(VIEWER)

    expect(message.answerHidden).to.equal(undefined)
    expect(message.content).to.equal('The answer [1][2]')
    expect(message.followUpQuestions).to.have.length(1)
    expect(message.reasoning).to.deep.equal([])
    expect(message.tools).to.deep.equal([])
    expect(message.notFound).to.deep.equal({ subject: 'x', hits: 0, line: 'l' })
    // Tool output can name records the answer never cited, and so can what the model said between its steps.
    expect(message.parts).to.deep.equal([{ type: 'text', content: 'visible answer text', isFinal: true }])
    for (const leaked of HIDDEN) expect(JSON.stringify(message), leaked).to.not.contain(leaked)
  })

  it("keeps a background job's card, without its steps, its task or the asker's run ids, and drops any other sub-agent", async () => {
    stubAccess(ALL)
    const job = { type: 'sub_agent', runId: 'job-1', parentRunId: 'turn-1', goal: 'Summarise the pages', status: 'completed', parts: [{ type: 'tool_call', toolName: 'knowledgegraph__lookup_record', resultPreview: TOOL_TEXT }] }
    stubConversation([{ ...richAnswer(), parts: [...richAnswer().parts, job] }])
    const message = await fetchConversation(VIEWER)

    expect(message.parts).to.deep.equal([
      { type: 'text', content: 'visible answer text', isFinal: true },
      // The goal is the task the asker's run gave the job: theirs, as its steps are.
      { type: 'sub_agent', status: 'completed', parts: [] },
    ])
    for (const leaked of [...HIDDEN, 'job-1', 'turn-1', 'Summarise the pages']) expect(JSON.stringify(message), leaked).to.not.contain(leaked)
  })

  it("a turn's response to a collaborator reads a message without a sender as the initiator's", async () => {
    stubAccess(ALL)
    // The frame holds each answer's turn from its question: an answer cut from it is hidden as unconfirmed.
    const out: any = await redactConversationFor(appConfig, viewerOf(COLLABORATOR, ORG), { initiator: OWNER, messages: [asked_(), richAnswer()] })
    expect(out.messages[1].content).to.equal('The answer [1][2]')
    expect(out.messages[1].reasoning).to.deep.equal([])
    expect(out.messages[1].tools).to.deep.equal([])
    for (const leaked of HIDDEN) expect(JSON.stringify(out.messages[1]), leaked).to.not.contain(leaked)
    const own: any = await redactConversationFor(appConfig, viewerOf(COLLABORATOR, ORG), { initiator: OWNER, messages: [asked_(), { ...richAnswer(), senderId: COLLABORATOR }] })
    expect(own.messages[1].reasoning).to.have.length(1)
  })

  it('the owner still gets reasoning and tool steps of their own answer', async () => {
    stubAccess(ALL)
    stubConversation([richAnswer()])
    const message = await fetchConversation(OWNER)
    expect(message.reasoning).to.have.length(1)
    expect(message.tools).to.deep.equal(richAnswer().tools)
    expect(message.parts).to.deep.equal(richAnswer().parts)
  })

  it('an agent conversation and the archive list drop them too', async () => {
    stubAccess(ALL)
    stubConversation([richAnswer()], [{ userId: VIEWER }], { agentKey: 'agent-1' })
    const r = res()
    const next = sinon.stub()
    await getAgentChat()(req(VIEWER, { params: { agentKey: 'agent-1', conversationId: SESSION } }), r, next)
    sinon.assert.notCalled(next)
    const wire = JSON.stringify(r.json.firstCall.args[0])
    expect(wire).to.contain('The answer [1][2]')
    for (const leaked of HIDDEN) expect(wire, leaked).to.not.contain(leaked)
    sinon.restore()

    stubAccess(ALL)
    // As the route mounts the archive list (its list scope), with the chat as an archive row reads it.
    sinon.stub(ChatSession, 'find').returns(chain([{ _id: SESSION, title: 't', initiator: OWNER, isShared: true, sharedWith: [{ userId: VIEWER }], updatedAt: new Date(), archivedBy: OWNER }]))
    sinon.stub(ChatSession, 'countDocuments').resolves(1)
    // The answer with its question: an archive judges each answer with its whole turn.
    sinon.stub(ChatSessionMessage, 'find').returns(chain([{ sessionId: SESSION, ...asked_() }, { sessionId: SESSION, ...richAnswer() }]))
    const list = res()
    await listArchives()(req(VIEWER), list, sinon.stub())
    const listed = JSON.stringify(list.json.firstCall.args[0])
    expect(listed).to.contain('The answer [1][2]')
    for (const leaked of HIDDEN) expect(listed, leaked).to.not.contain(leaked)
  })

  it("another user's tool row that stays shown carries no tool output", async () => {
    stubAccess([])
    stubConversation([
      { messageType: 'user_query', content: 'question' },
      { messageType: 'bot_response', content: 'Plain answer', citations: [] },
      { messageType: 'tool_call', content: SECRET, tools: [{ toolName: 'ask_user_question', toolResult: SECRET }] },
    ])
    const [, reply, row] = await fetchRows(VIEWER)
    expect(reply.content).to.equal('Plain answer')
    expect(row.answerHidden).to.equal(undefined)
    expect(row.content).to.equal('')
    expect(row.tools).to.deep.equal([])
    expect(JSON.stringify([reply, row])).to.not.contain(SECRET)
  })

  it('in a shared conversation each person keeps the steps of their own turns only, the owner included', async () => {
    const rows = [
      { messageType: 'user_query', content: 'mine' },
      { messageType: 'bot_response', content: 'owner answer', tools: [{ toolResult: 'OWNER-STEP' }] },
      { messageType: 'user_query', content: 'theirs', senderId: COLLABORATOR },
      { messageType: 'bot_response', content: 'collaborator answer', senderId: COLLABORATOR, tools: [{ toolResult: 'COLLAB-STEP' }] },
    ]
    for (const [reader, kept, dropped] of [
      [OWNER, 'OWNER-STEP', 'COLLAB-STEP'],
      [COLLABORATOR, 'COLLAB-STEP', 'OWNER-STEP'],
    ] as const) {
      stubAccess([])
      stubConversation(rows, [{ userId: VIEWER }, { userId: COLLABORATOR, accessLevel: 'write' }])
      const wire = JSON.stringify(await fetchRows(reader))
      expect(wire).to.contain('owner answer').and.to.contain('collaborator answer').and.to.contain(kept)
      expect(wire).to.not.contain(dropped)
      sinon.restore()
    }
  })

  it('the conversation a turn ends with drops them as a fetch does', async () => {
    stubAccess([])
    // Each answer with its question, as a frame that holds the turns.
    const final: any = await redactConversationFor(appConfig, viewerOf(OWNER, ORG), {
      messages: [
        { messageType: 'user_query', content: 'mine' },
        { messageType: 'bot_response', content: 'a', tools: [{ toolResult: 'OWN-STEP' }] },
        { messageType: 'user_query', content: 'theirs', senderId: COLLABORATOR },
        { messageType: 'bot_response', content: 'b', senderId: COLLABORATOR, tools: [{ toolResult: 'COLLAB-STEP' }] },
      ],
    })
    expect(JSON.stringify(final)).to.contain('OWN-STEP').and.to.not.contain('COLLAB-STEP')
  })

  it('a hidden answer names nothing in its not-found, limits or outcome notes', async () => {
    stubAccess([])
    stubConversation([{ ...answer(), notFound: { subject: SECRET }, limits: { line: SECRET }, runOutcome: { closing: SECRET } }])
    for (const reader of [VIEWER, OWNER]) {
      const message = await fetchConversation(reader)
      expect(message.answerHidden.reason).to.equal(reader === OWNER ? 'no_longer_accessible' : 'no_access')
      expect(JSON.stringify(message)).to.not.contain(SECRET)
    }
  })

  it("so does the harness's own citation check when it cannot be made", async () => {
    stubAccess([])
    const citations: any = {
      checksRecords: () => true,
      decide: () => Promise.resolve(CitationAccess.denyRecords(true)),
    }
    const rows = [
      { messageType: 'bot_response', content: `cites ${SECRET}`, citations: [{ citationId: citation(CIT_NO, 'rec-no', SECRET) }] },
      { messageType: 'user_query', content: 'question' },
      { messageType: 'bot_response', content: `no sources ${SECRET}` },
    ]
    // Each read behind its route's guard; the plain chat's handler takes the user directory before its checks.
    const reads = [
      { kind: {}, handler: () => behindGuard(realGuards(), 'read', getConversationById(appConfig, undefined, { citations }) as Handler, 'chat') as any },
      { kind: { agentKey: 'agent-1' }, handler: () => behindGuard(realGuards(), 'read', getAgentConversationById(appConfig, { citations }) as Handler, 'agent') as any },
    ]
    for (const { kind, handler } of reads) {
      stubConversation(rows, [{ userId: VIEWER }], kind)
      const r = res()
      const next = sinon.stub()
      await handler()(req(VIEWER, { params: { conversationId: SESSION, agentKey: 'agent-1' } }), r, next)
      sinon.assert.notCalled(next)
      const [first, , second] = r.json.firstCall.args[0].conversation.messages
      expect(first.answerHidden).to.deep.equal(unconfirmed)
      expect(second.answerHidden).to.deep.equal(unconfirmed)
      expect(JSON.stringify([first, second])).to.not.contain(SECRET)
      sinon.restore()
      stubAccess([])
    }
  })

  it("when the harness's citation check ran and refused a citation, the hidden answer says why: no access, not unconfirmed", async () => {
    stubAccess([])
    const citations: any = {
      checksRecords: () => true,
      // Decided: nothing of the record is readable to the reader (a source it names nothing about is refused).
      decide: () => Promise.resolve(CitationAccess.from(new Map())),
    }
    const rows = [
      { messageType: 'user_query', content: 'question' },
      { messageType: 'bot_response', content: `cites ${SECRET}`, citations: [{ citationId: citation(CIT_NO, 'rec-no', SECRET) }] },
      { messageType: 'user_query', content: 'next' },
      { messageType: 'bot_response', content: `follows ${SECRET}` },
    ]
    stubConversation(rows, [{ userId: VIEWER }])
    const r = res()
    const next = sinon.stub()
    await behindGuard(realGuards(), 'read', getConversationById(appConfig, undefined, { citations }) as Handler, 'chat')(
      req(VIEWER, { params: { conversationId: SESSION } }) as never,
      r as never,
      next as never,
    )
    sinon.assert.notCalled(next)
    const answers = r.json.firstCall.args[0].conversation.messages.filter((m: any) => m.messageType === 'bot_response')
    expect(answers[0].answerHidden).to.deep.equal({ redacted: true, reason: 'no_access' })
    // The answer after it was built on it: hidden as such, never as "couldn't confirm".
    expect(answers[1].answerHidden.reason).to.not.equal('access_check_unavailable')
    expect(JSON.stringify(answers)).to.not.contain(SECRET)
  })

  it("a failed access check hides another user's answer even when it names no record", async () => {
    stubAccess(null)
    stubConversation([
      { messageType: 'user_query', content: 'question' },
      { messageType: 'bot_response', content: `unchecked ${SECRET}`, citations: [{ citationId: citation(CIT_NO, 'rec-no', SECRET) }] },
      { messageType: 'bot_response', content: `no sources ${SECRET}` },
    ])
    const [question, first, second] = await fetchRows(VIEWER)
    expect(question.content).to.equal('question')
    expect(first.answerHidden).to.deep.equal(unconfirmed)
    expect(second.answerHidden).to.deep.equal(unconfirmed)
    expect(JSON.stringify([first, second])).to.not.contain(SECRET)
  })
})

/**
 * Stands in for a views extension that keeps another user's activity from a viewer: of what the per-record view left
 * of an activity transcript (its answer text and a background job's card), only the answer text. A question keeps
 * all of it.
 */
const withoutActivity = <T extends object>(view: T, row: object): T => {
  const m = row as { messageType?: string }
  if (m.messageType === 'user_query') return view
  const shown = view as Record<string, unknown>
  if (Array.isArray(shown.parts)) shown.parts = (shown.parts as Array<{ type?: string } | null>).filter((part) => part?.type === 'text')
  return view
}
/** A job that ran for the answer: the per-record view keeps its card, without its steps. */
const jobCard = () => ({ type: 'sub_agent', runId: 'job-1', parentRunId: 'turn-1', goal: 'Summarise the pages', status: 'completed', parts: [{ type: 'tool_call', toolName: 'knowledgegraph__lookup_record', resultPreview: TOOL_TEXT }] })
const useViewsWithoutActivity = () => {
  useConversationExtensions(undefined)
  useConversationExtensions({ views: { ...conversationExtensions().views, viewOthersRow: withoutActivity } })
}

describe("the owner reads a collaborator's turn the chat's own turn code wrote as one the harness wrote", () => {
  afterEach(() => sinon.restore())
  const COLLABORATOR = '999999999999999999999999'
  /** A write share's turn as the chat's turn code stores it: who wrote the question and who asked for the answer, no sender. */
  const collaboratorTurn = (answerOver: Record<string, unknown> = {}) => [
    { messageType: 'user_query', content: 'theirs', authorUserId: COLLABORATOR },
    { messageType: 'bot_response', content: 'collaborator answer', requestedBy: COLLABORATOR, ...answerOver },
  ]
  const ownerRead = async (citations: unknown) => {
    const r = res()
    const next = sinon.stub()
    await behindGuard(realGuards(), 'read', getConversationById(appConfig, undefined, { citations: citations as never }) as Handler, 'chat')(
      req(OWNER, { params: { conversationId: SESSION } }) as never,
      r as never,
      next as never,
    )
    sinon.assert.notCalled(next)
    return r.json.firstCall.args[0].conversation.messages as any[]
  }

  it('its citations pass the harness check with the owner\'s access, as a harness turn\'s do: it ran with the collaborator\'s', async () => {
    // The record check would show it; the harness check, which decides cited records here, refuses it.
    const citations = { checksRecords: () => true, decide: () => Promise.resolve(CitationAccess.denyRecords()) }
    const cites = { citations: [{ citationId: citation(CIT_NO, 'rec-no', SECRET) }] }
    const harnessTurn = [
      { messageType: 'user_query', content: 'theirs', senderId: COLLABORATOR },
      { messageType: 'bot_response', content: 'collaborator answer', senderId: COLLABORATOR, ...cites },
    ]
    const replies: any[] = []
    for (const rows of [collaboratorTurn(cites), harnessTurn]) {
      stubAccess(['rec-ok', 'rec-no'])
      stubConversation(rows, [{ userId: COLLABORATOR, accessLevel: 'write' }])
      replies.push((await ownerRead(citations))[1])
      sinon.restore()
    }

    const [ours, harness] = replies
    // The check ran and refused it: the reason is that, never "couldn't confirm".
    expect(harness.answerHidden, 'a harness turn').to.deep.equal({ redacted: true, reason: 'no_access' })
    expect(ours.answerHidden).to.deep.equal(harness.answerHidden)
    expect(JSON.stringify(ours)).to.not.contain(SECRET)
  })

  it('it leaves through the shared redactor, as every message that is not the reader\'s own', async () => {
    // One on a single line, so the text can be searched for it as it is.
    const secret = VECTOR_EXAMPLES.find((example) => /^[\x21-\x7e]+$/.test(example.secret))?.secret as string
    stubAccess([])
    const citations = { checksRecords: () => true, decide: () => Promise.resolve(CitationAccess.denyRecords()) }
    stubConversation(collaboratorTurn({ content: `the key is ${secret}` }), [{ userId: COLLABORATOR, accessLevel: 'write' }])
    const [, reply] = await ownerRead(citations)

    expect(reply.content).to.contain('the key is')
    expect(reply.content).to.not.contain(secret)
  })
})

describe("in a chat that was handed over, a turn that names no one is its owner's of that time", () => {
  afterEach(() => sinon.restore())
  const EARLIER = '888888888888888888888888'
  const handed = (...from: string[]) =>
    sinon.stub(handOvers, 'handedOverChats').resolves(new Map([[SESSION, { ownerId: OWNER, handedOver: from.map((by, i) => ({ from: by, seq: 2 * (i + 1) })) }]]))
  const steps = (text: string) => [
    { type: 'tool_call', toolCallId: 'c1', toolName: 'retrieval__search_internal_knowledge', status: 'completed', resultPreview: SECRET, resultSummary: SECRET },
    { type: 'text', content: text, isFinal: true },
  ]
  const at = (seq: number) => ({ _id: String(seq).repeat(24), sessionId: SESSION, orgId: ORG, seq })
  /** Two turns, neither naming anyone: the first from before the hand-over, the second the present owner's. */
  const rows = (over: Record<string, unknown> = {}, named: Record<string, unknown> = {}) => [
    { ...at(1), messageType: 'user_query', content: 'asked before', ...(named.requestedBy ? { authorUserId: named.requestedBy } : {}) },
    { ...at(2), messageType: 'bot_response', content: 'answered before', parts: steps('answered before'), ...over, ...named },
    { ...at(3), messageType: 'user_query', content: 'asked since' },
    { ...at(4), messageType: 'bot_response', content: 'answered since', parts: steps('answered since') },
  ]
  const read = async (messages: unknown[], readable: string[], deleted: string[] = []) => {
    stubAccess(readable, [], deleted)
    stubConversation(messages, [])
    const r = res()
    const next = sinon.stub()
    await getChat()(req(OWNER, { params: { conversationId: SESSION } }), r, next)
    sinon.assert.notCalled(next)
    return r.json.firstCall.args[0].conversation.messages as any[]
  }
  const cites = { citations: [{ citationId: citation(CIT_NO, 'rec-no', SECRET) }] }

  for (const [form, named] of [['names no one', {}], ['names who asked', { requestedBy: EARLIER }]] as const) {
    it(`an earlier owner's answer from a record the owner can't open is closed; it ${form}`, async () => {
      handed(EARLIER)
      const [question, answered] = await read(rows(cites, named), ['rec-ok'])
      expect(question.content).to.equal('asked before')
      expect(answered.answerHidden.redacted).to.equal(true)
      expect(JSON.stringify([question, answered])).to.not.contain(SECRET)
      expect(JSON.stringify(answered)).to.not.contain('answered before')
    })
    it(`from one the owner can open it is shown, without its steps; it ${form}`, async () => {
      handed(EARLIER)
      const [, answered] = await read(rows(cites, named), ['rec-no'])
      expect(answered.answerHidden).to.equal(undefined)
      expect(answered.content).to.equal('answered before')
      expect(JSON.stringify(answered.parts)).to.not.contain(SECRET)
    })
  }

  for (const [form, named] of [['names no one', {}], ['names who asked', { requestedBy: EARLIER }]] as const) {
    it(`an earlier owner's answer is judged by every record it rests on, cited or not; it ${form}`, async () => {
      handed(EARLIER)
      const uncited = rows({ sourcesRead: { recordIds: ['rec-no'], complete: true } }, named)
      const [, closed] = await read(uncited, ['rec-ok'])
      expect(closed.answerHidden.redacted).to.equal(true)
      expect(JSON.stringify(closed)).to.not.contain('answered before')
      sinon.restore()
      handed(EARLIER)
      expect((await read(uncited, ['rec-no']))[1].content).to.equal('answered before')
    })
    it(`a deleted source, cited or picked for the question, counts for it as a closed one does; it ${form}`, async () => {
      const picked = rows({}, named)
      Object.assign(picked[0]!, { appliedFilters: { apps: [], kb: [{ id: 'rec-no', name: 'Plan' }] } })
      for (const stored of [rows(cites, named), picked]) {
        sinon.restore()
        handed(EARLIER)
        const answered = (await read(stored, ['rec-ok'], ['rec-no']))[1]
        expect(answered.answerHidden.redacted).to.equal(true)
        expect(JSON.stringify(answered)).to.not.contain('answered before')
      }
    })
  }

  for (const deleted of [false, true]) {
    const picked = () => {
      const all = rows({ sourcesRead: { recordIds: ['rec-in-kb'], complete: true }, ...cites })
      Object.assign(all[0]!, { appliedFilters: { apps: [], kb: [{ id: 'kb-no', name: SECRET, nodeType: 'collection' }] } })
      return all
    }
    const gone = deleted ? ['kb-no', 'rec-no', 'rec-in-kb'] : []
    const which = deleted ? 'that was deleted' : "the owner can't open"
    const NO_NAME = { redacted: true, reason: 'no_access', name: 'Restricted source' }
    it(`the page: a collection ${which}, picked for an earlier owner's question, has neither name nor id, and the answer from it neither steps nor citation`, async () => {
      handed(EARLIER)
      const [question, answered] = await read(picked(), [], gone)
      expect(question.content).to.equal('asked before')
      expect(question.appliedFilters.kb).to.deep.equal([NO_NAME])
      expect(answered.answerHidden.redacted).to.equal(true)
      expect(answered.parts ?? []).to.deep.equal([])
      expect(answered.citations ?? []).to.deep.equal([])
      const wire = JSON.stringify([question, answered])
      for (const hidden of [SECRET, 'kb-no', 'rec-no', 'rec-in-kb', CIT_NO, 'answered before']) expect(wire, hidden).to.not.contain(hidden)
    })
    it(`the archive: a collection ${which}, picked for an earlier owner's question, has neither name nor id`, async () => {
      handed(EARLIER)
      stubAccess([], [], gone)
      sinon.stub(ChatSession, 'find').returns(chain([{ _id: SESSION, title: 't', initiator: OWNER, userId: OWNER, updatedAt: new Date(), archivedBy: OWNER }]))
      sinon.stub(ChatSession, 'countDocuments').resolves(1)
      sinon.stub(ChatSessionMessage, 'find').returns(chain(picked()))
      const r = res()
      const next = sinon.stub()
      await listArchives()(req(OWNER), r, next)
      sinon.assert.notCalled(next)
      const [question, answered] = r.json.firstCall.args[0].conversations[0].messages
      expect(question.appliedFilters.kb).to.deep.equal([NO_NAME])
      const wire = JSON.stringify([question, answered])
      for (const hidden of [SECRET, 'kb-no', 'answered before']) expect(wire, hidden).to.not.contain(hidden)
    })
  }

  describe("the owner's answer to the earlier owner's question goes by what its own run read", () => {
    const PICK = { appliedFilters: { apps: [], kb: [{ id: 'kb-no', name: SECRET, nodeType: 'collection' }, { id: 'kb-ok', name: 'Open', nodeType: 'collection' }] } }
    const REFERS = { referenceData: [{ name: SECRET, id: 'rec-no', recordId: 'rec-no' }] }
    const GIVEN = { sourcesGiven: { recordIds: [], complete: true } }
    const READ = { sourcesRead: { recordIds: ['rec-ok'], complete: true }, ...GIVEN }
    /** The earlier owner's question, asked again by `by`, whose answer stands in the turn. */
    const redone = (question: Record<string, unknown>, over: Record<string, unknown> = READ, by = OWNER) => [
      { ...at(1), messageType: 'user_query', content: 'asked before', authorUserId: EARLIER, ...question },
      { ...at(2), messageType: 'bot_response', content: 'answered again', requestedBy: by, inReplyTo: String(1).repeat(24), parts: steps('answered again'), ...over },
    ]
    const answerFor = async (stored: unknown[], readable = ['rec-ok', 'kb-ok']) => {
      sinon.restore()
      handed(EARLIER)
      return (await read(stored, readable))[1]
    }

    it('shown when it read only what is open to them, whatever closed source the question picked or refers to', async () => {
      for (const question of [PICK, REFERS, { ...PICK, ...REFERS }]) {
        const shown = await answerFor(redone(question))
        expect(shown.answerHidden, JSON.stringify(question)).to.equal(undefined)
        expect(shown.content).to.equal('answered again')
      }
    })

    it('shown when the turn was stored again as theirs, named only as its sender', async () => {
      const unnamed = { authorUserId: null, requestedBy: null, inReplyTo: null, copied: null, senderId: OWNER }
      const [question, answered] = redone({ appliedFilters: { apps: [], kb: [PICK.appliedFilters.kb[1]] } })
      const shown = await answerFor([{ ...question, ...unnamed }, { ...answered, ...unnamed }])
      expect(shown.answerHidden).to.equal(undefined)
      expect(shown.content).to.equal('answered again')
    })

    it('hidden when it read or cites a source that is closed to them', async () => {
      for (const over of [{ ...GIVEN, sourcesRead: { recordIds: ['rec-no', 'rec-ok'], complete: true } }, { ...READ, ...cites }])
        expect((await answerFor(redone(PICK, over))).answerHidden?.redacted, JSON.stringify(over)).to.equal(true)
      expect((await answerFor(redone(PICK), ['kb-ok'])).answerHidden?.redacted, 'what it read closed since').to.equal(true)
    })

    it('hidden when the row keeps no whole list of what its run was given', async () => {
      const unlisted = { sourcesRead: READ.sourcesRead }
      const given = [{}, { sourcesGiven: null }, { sourcesGiven: { recordIds: [], complete: false } }, { sourcesGiven: { recordIds: [], readCut: true, complete: true } }]
      for (const over of given)
        expect((await answerFor(redone(PICK, { ...unlisted, ...over }))).answerHidden?.redacted, JSON.stringify(over)).to.equal(true)
    })

    it('hidden when the question holds a file that is closed to them', async () => {
      const file = { attachments: [{ recordId: 'att-no', recordName: SECRET }] }
      expect((await answerFor(redone({ ...PICK, ...file }))).answerHidden?.redacted).to.equal(true)
    })

    it('hidden when the row does not say for certain what its run was given', async () => {
      // Named with @: it counts whoever a run read as.
      const NAMED = { appliedFilters: { apps: [], kb: PICK.appliedFilters.kb.map((pick) => ({ ...pick, mentioned: true })) } }
      const unsaid: Record<string, unknown>[] = [
        GIVEN,
        { ...GIVEN, sourcesRead: null },
        { ...GIVEN, sourcesRead: { recordIds: ['rec-ok'], complete: false } },
        { ...GIVEN, sourcesRead: { recordIds: ['rec-ok', 'live:1'], complete: true } },
        { ...GIVEN, sourcesRead: { recordIds: ['rec-ok'], complete: true, asAgent: true } },
        { ...READ, inReplyTo: undefined },
        { ...READ, inReplyTo: String(9).repeat(24) },
        { ...READ, copied: true },
        { ...READ, requestedBy: undefined },
      ]
      for (const over of unsaid) {
        const seen = await answerFor(redone(NAMED, over))
        expect(seen.answerHidden?.redacted, JSON.stringify(over)).to.equal(true)
        expect(JSON.stringify(seen)).to.not.contain('answered again')
      }
    })

    it("another person's answer, and the owner's to a question of their own, count the question's picks as before", async () => {
      expect((await answerFor(redone(PICK, READ, EARLIER))).answerHidden?.redacted).to.equal(true)
      expect((await answerFor(redone(PICK, READ, VIEWER))).answerHidden?.redacted).to.equal(true)
      expect((await answerFor(redone({ ...PICK, authorUserId: OWNER }))).answerHidden?.redacted).to.equal(true)
    })

    it('a member reads it only when the picked source and what it read are open to them', async () => {
      const seenBy = async (readable: string[]) => {
        sinon.restore()
        handed(EARLIER)
        stubAccess(readable)
        stubConversation(redone(PICK))
        const r = res()
        await getChat()(req(VIEWER, { params: { conversationId: SESSION } }), r, sinon.stub())
        return r.json.firstCall.args[0].conversation.messages[1]
      }
      for (const readable of [['rec-ok', 'kb-ok'], ['kb-no', 'kb-ok'], []])
        expect((await seenBy(readable)).answerHidden?.redacted, readable.join()).to.equal(true)
      expect((await seenBy(['rec-ok', 'kb-ok', 'kb-no'])).answerHidden).to.equal(undefined)
    })
  })

  it('what a tool returned to an earlier owner stays out', async () => {
    handed(EARLIER)
    const [, answered] = await read(rows(), [])
    expect(JSON.stringify(answered)).to.not.contain(SECRET)
  })

  it("the owner's own later answers keep their text and steps", async () => {
    handed(EARLIER)
    const messages = await read(rows(cites), [])
    expect(messages[3].content).to.equal('answered since')
    expect(messages[3].answerHidden).to.equal(undefined)
    expect(JSON.stringify(messages[3].parts)).to.contain(SECRET)
  })

  it('no reply tells whose chat it was', async () => {
    handed(EARLIER)
    expect(JSON.stringify(await read(rows(cites), ['rec-no']))).to.not.contain(EARLIER)
  })

  it('back with its first owner, the chat reads as one that was never handed over', async () => {
    const never = await read(rows(cites), ['rec-ok'])
    sinon.restore()
    sinon.stub(handOvers, 'handedOverChats').resolves(
      new Map([[SESSION, { ownerId: OWNER, handedOver: [{ from: OWNER, seq: 4 }, { from: EARLIER, seq: 4 }] }]]),
    )
    expect(await read(rows(cites), ['rec-ok'])).to.deep.equal(never)
  })
})

describe('what a viewer sees of another user\'s reasoning and tool steps', () => {
  afterEach(() => {
    sinon.restore()
    useConversationExtensions(undefined)
  })
  const unconfirmed = { redacted: true, reason: 'access_check_unavailable' }
  const readableAll = ['rec-ok', 'rec-no', 'att-ok', 'att-no', R_OK, R_NO, 'app-ok-not-checked', 'https://x/ok', SECRET_URL]

  it('by default, what OSS #6619 leaves: an answer whose every source and artifact is readable keeps its text, never its steps', async () => {
    stubAccess(readableAll)
    stubConversation([richAnswer()])
    // Its artifact too is readable: the artifact check admits it, and the step that made it still stays out.
    const artifacts = new SharedArtifactService(new InMemoryArtifactReadAccess().grant('Bearer t', R_NO))
    const readingArtifacts = () =>
      behindGuard(realGuards(), 'read', getConversationById(appConfig, undefined, { artifacts }) as Handler, 'chat') as any
    const message = await fetchConversation(VIEWER, readingArtifacts)

    expect(message.answerHidden).to.equal(undefined)
    expect(message.content).to.equal('The answer [1][2]')
    expect(message.reasoning).to.deep.equal([])
    expect(message.tools).to.deep.equal([])
    expect(message.parts).to.deep.equal([{ type: 'text', content: 'visible answer text', isFinal: true }])
  })

  it('what the views extension leaves of an answer whose every source is readable', async () => {
    useViewsWithoutActivity()
    stubAccess(readableAll)
    stubConversation([{ ...richAnswer(), parts: [...richAnswer().parts, jobCard()] }])
    const message = await fetchConversation(VIEWER)

    expect(message.answerHidden).to.equal(undefined)
    expect(message.content).to.equal('The answer [1][2]')
    expect(message.followUpQuestions).to.have.length(1)
    expect(message.reasoning).to.deep.equal([])
    expect(message.tools).to.deep.equal([])
    // The job's card, which the per-record view keeps, is the extension's to take away.
    expect(message.parts).to.deep.equal([{ type: 'text', content: 'visible answer text', isFinal: true }])
    const wire = JSON.stringify(message)
    for (const leaked of [TOOL_TEXT, 'thinking prose', 'I looked at the pages', 'narration between steps', 'Summarise the pages']) {
      expect(wire, leaked).to.not.contain(leaked)
    }
  })

  it('a views extension that gives back what the per-record view cut is cut again', async () => {
    // As stored: every step, the text between them, and the not-found names.
    const givesBack = <T extends object>(view: T, row: object): T => ({ ...view, ...(row as object) }) as T
    useConversationExtensions(undefined)
    useConversationExtensions({ views: { ...conversationExtensions().views, viewOthersRow: givesBack } })
    stubAccess(readableAll)
    stubConversation([{ ...richAnswer(), notFound: { subject: 'x', hits: 0, near: [TOOL_TEXT] } }])
    const message = await fetchConversation(VIEWER)

    expect(message.reasoning).to.deep.equal([])
    expect(message.tools).to.deep.equal([])
    expect(message.parts).to.deep.equal([{ type: 'text', content: 'visible answer text', isFinal: true }])
    expect(message.notFound).to.deep.equal({ subject: 'x', hits: 0 })
    for (const leaked of [TOOL_TEXT, 'thinking prose', 'I looked at the pages', 'narration between steps']) {
      expect(JSON.stringify(message), leaked).to.not.contain(leaked)
    }
  })

  it('the owner\'s own answer is not the views extension\'s: it keeps reasoning and tool steps', async () => {
    useViewsWithoutActivity()
    stubAccess(readableAll)
    stubConversation([richAnswer()])
    const message = await fetchConversation(OWNER)

    expect(message.reasoning).to.have.length(1)
    expect(message.tools).to.deep.equal(richAnswer().tools)
    expect(message.parts).to.deep.equal(richAnswer().parts)
  })

  it('another user\'s tool row that stays shown goes through the views extension too', async () => {
    useViewsWithoutActivity()
    stubAccess([])
    stubConversation([
      { messageType: 'user_query', content: 'question' },
      { messageType: 'bot_response', content: 'Plain answer', citations: [] },
      { messageType: 'tool_call', content: SECRET, tools: [{ toolName: 'ask_user_question', toolResult: SECRET }] },
    ])
    const r = res()
    await getChat()(req(VIEWER, { params: { conversationId: SESSION } }), r, sinon.stub())
    const [, reply, row] = r.json.firstCall.args[0].conversation.messages

    expect(reply.content).to.equal('Plain answer')
    expect(row.answerHidden).to.equal(undefined)
    expect(row.content).to.equal('')
    expect(row.tools).to.deep.equal([])
    expect(JSON.stringify(r.json.firstCall.args[0])).to.not.contain(SECRET)
  })

  it('a failed access check hides another user\'s answer even when it names no record', async () => {
    stubAccess(null)
    stubConversation([
      { messageType: 'user_query', content: 'question' },
      { messageType: 'bot_response', content: `unchecked ${SECRET}`, citations: [{ citationId: citation(CIT_NO, 'rec-no', SECRET) }] },
      { messageType: 'bot_response', content: `no sources ${SECRET}` },
    ])
    const r = res()
    await getChat()(req(VIEWER, { params: { conversationId: SESSION } }), r, sinon.stub())
    const [question, first, second] = r.json.firstCall.args[0].conversation.messages

    expect(question.content).to.equal('question')
    expect(first.answerHidden).to.deep.equal(unconfirmed)
    expect(second.answerHidden).to.deep.equal(unconfirmed)
    expect(JSON.stringify(r.json.firstCall.args[0])).to.not.contain(SECRET)
  })
})

describe('the detail hands the rows the reader check shaped to the detail extension', () => {
  afterEach(() => {
    sinon.restore()
    useConversationExtensions(undefined)
  })

  const turn = () => [
    { messageType: 'user_query', content: 'question' },
    { messageType: 'tool_call', content: SECRET, tools: [{ toolName: 'ask_user_question', toolResult: SECRET }] },
    { messageType: 'bot_response', content: 'Plain answer', citations: [] },
  ]
  /** An extension that records what it is given and marks every row it gives back; views keep others' tool output. */
  const recording = () => {
    const seen: Array<{ before: any[]; shown: any[] }> = []
    useViewsWithoutActivity()
    useConversationExtensions({
      views: conversationExtensions().views,
      details: {
        decorate: (_req, response) => Promise.resolve(response),
        afterReaderCheck: (before, shown) => {
          seen.push({ before: [...before] as any[], shown: [...shown] as any[] })
          return shown.map((m) => ({ ...(m as object), marked: true }) as typeof m)
        },
      },
    })
    return seen
  }
  const expectHandedOver = (seen: Array<{ before: any[]; shown: any[] }>, rows: any[]) => {
    expect(seen).to.have.length(1)
    expect(seen[0]!.before.map((m) => m.messageType)).to.deep.equal(['user_query', 'tool_call', 'bot_response'])
    // What it is handed is the reader check's view, as the views extension shows it: here without the card's tool output.
    expect(seen[0]!.shown[1].tools).to.deep.equal([])
    expect(rows.map((m) => m.marked)).to.deep.equal([true, true, true])
  }

  it('a chat: the rows it was given and the rows as shown, in order; the response is what it gives back', async () => {
    const seen = recording()
    stubAccess([])
    stubConversation(turn())
    const r = res()
    await getChat()(req(VIEWER, { params: { conversationId: SESSION } }), r, sinon.stub())

    expectHandedOver(seen, r.json.firstCall.args[0].conversation.messages)
  })

  it('an agent conversation the same way', async () => {
    const seen = recording()
    stubAccess([])
    sinon.stub(ProjectService, 'getAccessibleProjectIds').resolves([])
    sinon.stub(ProjectService, 'orgHasTeamMembers').resolves(false)
    sinon.stub(Users, 'find').returns(chain([]))
    sinon.stub(ChatSession, 'findOne').returns(chain({ _id: SESSION, orgId: ORG, userId: OWNER, agentKey: 'agent-1', title: 't', initiator: OWNER, isShared: true, sharedWith: [{ userId: VIEWER }], status: 'complete' }))
    sinon.stub(ChatSession, 'find').returns(chain([]))
    sinon.stub(ChatSessionMessage, 'countDocuments').resolves(3)
    sinon.stub(ChatSessionMessage, 'find').returns(chain(turn()))
    const r = res()
    const next = sinon.stub()
    await getAgentChat()(req(VIEWER, { params: { conversationId: SESSION, agentKey: 'agent-1' } }), r, next)

    sinon.assert.notCalled(next)
    expectHandedOver(seen, r.json.firstCall.args[0].conversation.messages)
  })
})

describe('a share viewer and a card reply in the stored row order', () => {
  afterEach(() => sinon.restore())
  const TYPED = 'Use the SECRET-TITLE-memo please'
  const card = { messageType: 'tool_call', content: '', tools: [{ toolName: 'ask_user_question', toolResult: { questions: [{ uuid: 'q1', question: 'Which one?', options: [{ id: 'o1', label: 'SECRET-TITLE-memo' }] }] } }], createdAt: new Date(1001) }
  // The answer of a card turn keeps the card only as a call among its parts.
  const parked = {
    messageType: 'bot_response', content: '', citations: [], tools: [],
    parts: [{ type: 'tool_call', toolCallId: 'call-ask', toolName: 'internaltools__ask_user_question', status: 'completed', resultSummary: 'Completed successfully' }],
    createdAt: new Date(1002),
  }
  const ask = { messageType: 'user_query', content: 'Summarise the plan', createdAt: new Date(1000) }
  const reply = { messageType: 'user_query', content: TYPED, createdAt: new Date(1003) }
  const after = { messageType: 'bot_response', content: 'Done.', citations: [], createdAt: new Date(1004) }
  const FILTERS = { apps: [], kb: [], recordGroups: [], records: [{ id: 'rec-secret', name: 'SECRET-FILTER-NAME' }], recordsExact: [] }
  const view = async (rows: any[], query: Record<string, string> = {}, who = VIEWER) => {
    stubAccess([])
    stubConversation(rows)
    sinon.stub(MongoConversationRepository.prototype, 'listMessages').callsFake(async (_id: string, q: { skip?: number; limit?: number; afterSeq?: number; maxSeq?: number; order?: 'asc' | 'desc' }) => {
      const kept = placed(rows, { seq: { $gt: q.afterSeq, $lte: q.maxSeq } })
      const ordered = q.order === 'desc' ? kept.reverse() : kept
      const skip = q.skip ?? 0
      return ordered.slice(skip, skip + (q.limit ?? ordered.length)).map((dto) => ({ dto: { ...dto } })) as any
    })
    const r = res()
    await getChat()(req(who, { params: { conversationId: SESSION }, query }), r, sinon.stub() as any)
    return r.json.firstCall.args[0].conversation.messages as any[]
  }

  it('hides a typed reply that directly follows the card row', async () => {
    const v = await view([ask, card, reply, after])
    expect(JSON.stringify(v)).to.not.contain(TYPED)
  })

  it('hides a typed reply after the card row and the parked answer', async () => {
    const v = await view([ask, card, parked, reply, after])
    expect(JSON.stringify(v)).to.not.contain(TYPED)
    expect(JSON.stringify(v)).to.contain('Summarise the plan')
  })

  it('hides a typed reply on a page that starts at the reply', async () => {
    // The newest page of two rows holds the reply and its answer; the card turn is on the page before it.
    const v = await view([ask, card, parked, reply, after], { page: '1', limit: '2' })
    expect(v.map((m) => m.messageType)).to.deep.equal(['user_query', 'bot_response'])
    expect(JSON.stringify(v)).to.not.contain(TYPED)
  })

  it('shows an ordinary question on a page that starts at it', async () => {
    const plainAnswer = { messageType: 'bot_response', content: 'Plan.', citations: [], createdAt: new Date(1001) }
    const next = { messageType: 'user_query', content: 'And the budget?', createdAt: new Date(1002) }
    const v = await view([ask, plainAnswer, next, after], { page: '1', limit: '2' })
    expect(v[0].content).to.equal('And the budget?')
  })

  it('shows the owner the typed reply', async () => {
    const v = await view([ask, card, parked, reply, after], {}, OWNER)
    expect(JSON.stringify(v)).to.contain(TYPED)
  })

  it('keeps the applied filters of a card reply without ids redacted', async () => {
    const v = await view([ask, card, { ...reply, content: 'User selections:\n1. "Which one?" -> A', appliedFilters: FILTERS }, after])
    expect(JSON.stringify(v)).to.not.contain('SECRET-FILTER-NAME')
    expect(JSON.stringify(v)).to.not.contain('rec-secret')
  })

  it('keeps the applied filters and attachments of a card reply with ids redacted', async () => {
    const v = await view([ask, card, { ...reply, answers: [{ questionUuid: 'q1', optionIds: ['o1'] }], appliedFilters: FILTERS, attachments: [{ recordId: 'att-secret', recordName: 'SECRET-ATTACHMENT.pdf' }] }, after])
    const wire = JSON.stringify(v)
    expect(wire).to.not.contain('SECRET-FILTER-NAME')
    expect(wire).to.not.contain('SECRET-ATTACHMENT')
    expect(wire).to.not.contain('q1')
  })
})

describe('who sees a card reply', () => {
  afterEach(() => sinon.restore())
  const SECRET_ID = 'rec-secret'
  const TITLE = 'Secret merger memo'
  const TEXT = 'User selections:\n1. "Which report?" → Q3 report'
  const payload = { name: 'ask_user_question', questions: [{ uuid: 'q-1', question: 'Which report?', options: [{ id: 'o1', label: 'Q3 report' }, { id: 'o2', label: 'Q4 report' }] }] }
  const cardRow = () => ({ messageType: 'tool_call', content: '', tools: [{ toolName: 'internaltools__ask_user_question', toolResult: payload }] })
  const parkedAnswer = () => ({
    messageType: 'bot_response',
    content: '',
    tools: [],
    parts: [{ type: 'tool_call', toolCallId: 'c1', toolName: 'internaltools__ask_user_question', args: JSON.stringify(payload), status: 'completed' }],
  })
  const view = async (who: string, messages: any[], opts: Record<string, unknown> = {}) =>
    (await redactMessagesFor(appConfig, { userId: who, orgId: ORG }, messages as any, () => OWNER, opts)) as any[]
  const question = { messageType: 'user_query', content: 'Find the report' }
  const done = { messageType: 'bot_response', content: 'Here it is.' }

  it('hides a typed reply after the card row and the parked answer', async () => {
    stubAccess([])
    const v = await view(VIEWER, [question, cardRow(), parkedAnswer(), { messageType: 'user_query', content: 'the March one, the merger memo' }, done])
    expect(v[3].content, JSON.stringify(v[3])).to.equal('')
  })

  it('hides a typed reply after the card row and an answer that kept no card call', async () => {
    stubAccess([])
    const plainAnswer = { messageType: 'bot_response', content: 'Which report do you mean?', tools: [], parts: [] }
    const v = await view(VIEWER, [question, cardRow(), plainAnswer, { messageType: 'user_query', content: 'the March one' }, done])
    expect(v[3].content).to.equal('')
  })

  it('drops the card stamped on the answer for a viewer, and still hides the reply after it', async () => {
    stubAccess([])
    const stampedAnswer = { messageType: 'bot_response', content: '', tools: [{ toolName: 'ask_user_question', toolResult: payload }], parts: [] }
    const v = await view(VIEWER, [question, stampedAnswer, { messageType: 'user_query', content: 'the March one' }, done])
    const wire = JSON.stringify(v)
    for (const secret of ['q-1', 'o1', 'Q3 report', 'Which report?']) expect(wire, secret).to.not.contain(secret)
    expect(v[1].tools).to.deep.equal([])
    expect(v[2].content).to.equal('')
    // The owner sees the card on the answer.
    const own = await view(OWNER, [question, stampedAnswer, { messageType: 'user_query', content: 'the March one' }, done])
    expect(own[1].tools[0].toolResult.questions[0].uuid).to.equal('q-1')
  })

  it('hides a typed reply after an answer whose card is only among its parts', async () => {
    stubAccess([])
    const v = await view(VIEWER, [question, parkedAnswer(), { messageType: 'user_query', content: 'the March one' }, done])
    expect(v[2].content).to.equal('')
  })

  it('drops attachments of a card reply the viewer cannot read', async () => {
    stubAccess([])
    const v = await view(VIEWER, [question, cardRow(), { messageType: 'user_query', content: TEXT, answers: [{ questionUuid: 'q-1', optionIds: ['o1'] }], attachments: [{ recordId: SECRET_ID, recordName: TITLE }] }, done])
    const wire = JSON.stringify(v[2])
    expect(wire).to.not.contain(SECRET_ID)
    expect(wire).to.not.contain(TITLE)
  })

  it('withholds applied filters of a card reply naming a record the viewer cannot read', async () => {
    stubAccess([])
    const v = await view(VIEWER, [question, cardRow(), { messageType: 'user_query', content: TEXT, answers: [{ questionUuid: 'q-1', optionIds: ['o1'] }], appliedFilters: { apps: [], kb: [], recordGroups: [], records: [{ id: SECRET_ID, name: TITLE }], recordsExact: [] } }, done])
    const wire = JSON.stringify(v[2])
    expect(wire).to.not.contain(SECRET_ID)
    expect(wire).to.not.contain(TITLE)
  })

  it('withholds reference data of a card reply naming a record the viewer cannot read', async () => {
    stubAccess([])
    const v = await view(VIEWER, [question, cardRow(), { messageType: 'user_query', content: TEXT, answers: [{ questionUuid: 'q-1', optionIds: ['o1'] }], referenceData: [{ name: TITLE, recordId: SECRET_ID }] }, done])
    expect(JSON.stringify(v[2])).to.not.contain(TITLE)
  })

  it('hides a pick after a block of answer choices even when its ids were not kept', async () => {
    stubAccess([])
    const v = await view(VIEWER, [
      { messageType: 'user_query', content: 'Summarise the plan' },
      { messageType: 'bot_response', content: 'Plan.', answerChoices: { id: 'blk-1', label: 'Use another copy', options: [{ id: 'o1', recordId: SECRET_ID }] } },
      { messageType: 'user_query', content: 'Use another copy: Option 1' },
      { messageType: 'bot_response', content: 'Re-answered.' },
    ])
    expect(v[2].content, JSON.stringify(v[2])).to.equal('')
  })

  it('hides a tapped reply known only by its text', async () => {
    stubAccess([])
    const v = await view(VIEWER, [{ messageType: 'user_query', content: TEXT }, done])
    expect(v[0].content).to.equal('')
  })

  it('shows an ordinary question after an ordinary answer', async () => {
    stubAccess([])
    const v = await view(VIEWER, [question, done, { messageType: 'user_query', content: 'And the budget?' }, done])
    expect(v[2].content).to.equal('And the budget?')
  })

  it('hides a question whose turn begins before rows that could not be read', async () => {
    stubAccess([])
    const rows = [{ messageType: 'user_query', content: 'the second one' }, done]
    expect((await view(VIEWER, rows, { leadUnknown: true }))[0].content).to.equal('')
    expect((await view(VIEWER, rows))[0].content).to.equal('the second one')
  })

  it('shows the owner the reply, its ids and its own attachments', async () => {
    stubAccess([SECRET_ID])
    const v = await view(OWNER, [question, cardRow(), { messageType: 'user_query', content: TEXT, answers: [{ questionUuid: 'q-1', optionIds: ['o1'] }], attachments: [{ recordId: SECRET_ID, recordName: TITLE }] }, done])
    expect(v[2].content).to.equal(TEXT)
    expect(v[2].answers).to.deep.equal([{ questionUuid: 'q-1', optionIds: ['o1'] }])
    expect(JSON.stringify(v[2])).to.contain(SECRET_ID)
  })

  it('hides a reply after two cards in a row, and neither card shows its ids', async () => {
    stubAccess([])
    const v = await view(VIEWER, [question, cardRow(), cardRow(), { messageType: 'user_query', content: 'the second' }])
    expect(v[3].content).to.equal('')
    expect(JSON.stringify(v)).to.not.contain('q-1')
  })

  it('hides a first-row reply that carries answers', async () => {
    stubAccess([])
    const v = await view(VIEWER, [{ messageType: 'user_query', content: 'the March one', answers: [{ questionUuid: 'q-1', optionIds: ['o1'] }] }])
    expect(v[0].content).to.equal('')
    expect(v[0]).to.not.have.property('answers')
  })
})

describe('a question that opens with a quote, in what a turn and a run send to a reader', () => {
  const quoting = 'Quoted excerpt:\n"""\na\n"""\n\nCANARY\n"""\n\nIs this right?'
  const views: Array<[string, (who: string, chat: any) => Promise<any>]> = [
    ["a turn's response", (who, chat) => redactConversationFor(appConfig, viewerOf(who, ORG), chat)],
    ["a run's closing frame", (who, chat) => redactRunConversationFor(appConfig, viewerOf(who, ORG), chat, { citationsDecided: true, checkFailed: false })],
  ]

  beforeEach(() => configureVisibility({ switchAt: async () => undefined, labelRule: async () => false }))
  afterEach(() => {
    sinon.restore()
    resetVisibility()
  })

  for (const [name, view] of views) {
    for (const agentKey of [undefined, 'helper']) {
      it(`${name} ${agentKey ? 'in an agent chat' : 'in a chat'} holds it whole for its author alone`, async () => {
        stubAccess(['rec-ok', 'rec-no', 'att-ok', 'att-no'])
        const chat = () => ({
          _id: SESSION, orgId: ORG, initiator: OWNER, userId: OWNER, sharedWith: [{ userId: VIEWER }], agentKey,
          messages: [{ ...asked_(), content: quoting }, answer(), { ...asked_(), content: 'And now?', authorUserId: VIEWER }],
        })
        const theirs = await view(VIEWER, chat())
        expect(theirs.messages[0].content).to.equal('Is this right?')
        expect(theirs.messages[2].content).to.equal('And now?')
        expect(JSON.stringify(theirs)).to.not.contain('CANARY')
        expect((await view(OWNER, chat())).messages[0].content).to.equal(quoting)
      })
    }
  }

  it("a run's closing frame says why a run failed only to who asked it", async () => {
    stubAccess(['rec-ok', 'rec-no', 'att-ok', 'att-no'])
    const entry = (message: string, requestedBy: string) => ({ message, requestedBy })
    const frame = (who: string, by: string) =>
      redactRunConversationFor(
        appConfig,
        viewerOf(who, ORG),
        {
          _id: SESSION, orgId: ORG, initiator: OWNER, userId: OWNER, sharedWith: [{ userId: VIEWER }], messages: [],
          status: 'Failed', failReason: 'why', failedRunBy: by, conversationErrors: [entry('earlier', OWNER), entry('why', by)],
        },
        { citationsDecided: true, checkFailed: false },
      )
    const own = await frame(OWNER, OWNER)
    expect(own.failReason).to.equal('why')
    expect(own.conversationErrors).to.deep.equal([entry('earlier', OWNER), entry('why', OWNER)])
    const anothers = await frame(OWNER, VIEWER)
    expect(anothers).to.not.have.any.keys('failReason', 'failedRunBy')
    expect(anothers.conversationErrors).to.deep.equal([entry('earlier', OWNER)])
    for (const by of [OWNER, VIEWER]) expect(await frame(VIEWER, by)).to.not.have.any.keys('failReason', 'failedRunBy', 'conversationErrors')
  })
})

describe('the people a turn was filtered to', () => {
  const PEOPLE = [{ roles: ['author'], ids: ['person-1'], labels: ['Priya Shah'] }]
  const question = () => ({
    messageType: 'user_query',
    content: 'what did she write',
    appliedFilters: {
      people: PEOPLE,
      records: [],
    },
  })

  afterEach(() => sinon.restore())

  it('another viewer of the conversation gets no people, ids or labels, and keeps the other keys', async () => {
    sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: { accessible: [] } } as any)
    const [out]: any[] = await redactMessagesFor(appConfig, viewerOf(VIEWER, ORG), [question()] as any, () => OWNER)
    expect(out.appliedFilters).to.not.have.property('people')
    expect(JSON.stringify(out)).to.not.contain('Priya Shah').and.not.contain('person-1')
    expect(out.appliedFilters.records).to.deep.equal([])
  })

  it('the person who asked gets their people unchanged, with the other keys', async () => {
    sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: { accessible: [] } } as any)
    const [out]: any[] = await redactMessagesFor(appConfig, viewerOf(OWNER, ORG), [question()] as any, () => OWNER)
    expect(out.appliedFilters).to.deep.equal(question().appliedFilters)
  })

  it('a collaborator viewing their own sent message keeps the people', async () => {
    sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: { accessible: [] } } as any)
    const sent = { ...question(), senderId: VIEWER }
    const [out]: any[] = await redactMessagesFor(appConfig, viewerOf(VIEWER, ORG), [sent] as any, (m) => String((m as any).senderId))
    expect(out.appliedFilters.people).to.deep.equal(PEOPLE)
  })

  it('a message sent by a collaborator is that collaborator\'s: the owner is another viewer of it', async () => {
    sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: { accessible: [] } } as any)
    const sent = { ...question(), senderId: VIEWER }
    const [out]: any[] = await redactMessagesFor(appConfig, viewerOf(OWNER, ORG), [sent] as any, (m) => String((m as any).senderId))
    expect(out.appliedFilters).to.not.have.property('people')
  })
})

describe('the people a turn was filtered to: the conversation detail route', () => {
  const PEOPLE = [{ roles: ['author'], ids: ['person-secret-1'], labels: ['Priya Secret'] }]
  const THIRD = '999999999999999999999999'
  // A question as the store holds it: its asker in `authorUserId` (the owner's own carry none).
  const asked = (authorUserId: string | undefined) => ({
    _id: 'a1a1a1a1a1a1a1a1a1a1a1a1',
    messageType: 'user_query',
    content: 'what did she write',
    ...(authorUserId !== undefined && { authorUserId }),
    appliedFilters: { people: PEOPLE, records: [] },
  })

  // The route as it runs with answer labels on: questions skip the per-record view (`unlabelledAnswers`).
  beforeEach(() => configureVisibility({ switchAt: async () => undefined, labelRule: async () => true }))
  afterEach(() => {
    sinon.restore()
    resetVisibility()
  })

  it('a member who is not the asker gets no people, ids or labels from GET /conversations/:id', async () => {
    stubAccess([])
    stubConversation([asked(THIRD)])
    const message = await fetchConversation(VIEWER)
    expect(message.appliedFilters).to.not.have.property('people')
    expect(JSON.stringify(message)).to.not.contain('Priya Secret').and.not.contain('person-secret-1')
  })

  it('the owner reading a collaborator question gets none either', async () => {
    stubAccess([])
    stubConversation([asked(VIEWER)])
    const message = await fetchConversation(OWNER)
    expect(message.appliedFilters).to.not.have.property('people')
    expect(JSON.stringify(message)).to.not.contain('Priya Secret')
  })

  it('the asker keeps their own people, a collaborator and the owner alike', async () => {
    stubAccess([])
    stubConversation([asked(VIEWER)])
    expect((await fetchConversation(VIEWER)).appliedFilters.people).to.deep.equal(PEOPLE)
    sinon.restore()
    stubAccess([])
    stubConversation([asked(undefined)])
    expect((await fetchConversation(OWNER)).appliedFilters.people).to.deep.equal(PEOPLE)
  })
})

describe('the people a turn was filtered to: whose row it is, with answer labels on and off', () => {
  const PEOPLE = [{ roles: ['author'], ids: ['person-secret-2'], labels: ['Priya Hidden'] }]
  const THIRD = '999999999999999999999999'
  const row = (who: Record<string, unknown>, messageType = 'user_query') => ({
    _id: 'a2a2a2a2a2a2a2a2a2a2a2a2',
    messageType,
    content: 'what did she write',
    ...who,
    appliedFilters: { people: PEOPLE, records: [] },
  })

  afterEach(() => {
    sinon.restore()
    resetVisibility()
  })

  // Each case names the row's author the way a different writer stores it, and who reads the row.
  const cases: Array<{ name: string; row: Record<string, unknown>; reader: string; keeps: boolean }> = [
    { name: 'authorUserId a third member, read by a member', row: row({ authorUserId: THIRD }), reader: VIEWER, keeps: false },
    { name: 'authorUserId a third member, read by the owner', row: row({ authorUserId: THIRD }), reader: OWNER, keeps: false },
    { name: 'only senderId a third member, read by a member', row: row({ senderId: THIRD }), reader: VIEWER, keeps: false },
    { name: 'only senderId a third member, read by the owner', row: row({ senderId: THIRD }), reader: OWNER, keeps: false },
    { name: 'only requestedBy a third member, read by a member', row: row({ requestedBy: THIRD }), reader: VIEWER, keeps: false },
    { name: 'only requestedBy a third member, read by the owner', row: row({ requestedBy: THIRD }), reader: OWNER, keeps: false },
    { name: 'a note by a third member, read by a member', row: row({ authorUserId: THIRD }, 'note'), reader: VIEWER, keeps: false },
    { name: 'only senderId the reader, read by that reader', row: row({ senderId: VIEWER }), reader: VIEWER, keeps: true },
    { name: 'a row naming nobody, read by the owner', row: row({}), reader: OWNER, keeps: true },
  ]

  for (const labelsOn of [true, false]) {
    for (const c of cases) {
      it(`${c.name}, answer labels ${labelsOn ? 'on' : 'off'}: ${c.keeps ? 'keeps' : 'gets no'} people`, async () => {
        configureVisibility({ switchAt: async () => undefined, labelRule: async () => labelsOn })
        stubAccess([])
        stubConversation([c.row])
        const message = await fetchConversation(c.reader)
        if (c.keeps) {
          expect(message.appliedFilters.people).to.deep.equal(PEOPLE)
        } else {
          expect(message.appliedFilters).to.not.have.property('people')
          expect(JSON.stringify(message)).to.not.contain('Priya Hidden').and.not.contain('person-secret-2')
        }
      })
    }
  }
})

describe("the page judges an answer's steps as they are stored", () => {
  afterEach(() => sinon.restore())
  const TEXT = 'The pay is CANARY-98765.'
  const answerWith = (over: object) => ({
    _id: 'abababababababababababab', messageType: 'bot_response', content: TEXT, citations: [], sourcesRead: { recordIds: ['rec-ok'], complete: true }, ...over,
  })
  const said: MessagePart = { type: 'text', content: TEXT, isFinal: true }
  // As a run stored it before its list counted an engine's work: a complete list, and the engine's task.
  const engine = answerWith({ parts: [engineTaskPart({ taskId: 'task-1', frames: [] } as unknown as Parameters<typeof engineTaskPart>[0], 'run-1'), said] })
  const shows = async (send: (who: string) => Promise<unknown>, row: object, kind: object = {}) => {
    const seen: Record<string, boolean> = {}
    for (const [name, who] of [['asker', OWNER], ['member', VIEWER]] as const) {
      sinon.restore()
      stubAccess(['rec-ok'])
      stubConversation([asked(), row], undefined, kind)
      pageReads([asked(), row])
      seen[name] = JSON.stringify(await send(who)).includes('CANARY-98765')
    }
    return seen
  }
  const sent = async (handler: any, r: any) => {
    const out = res()
    const next = sinon.stub()
    await handler(r, out, next)
    sinon.assert.notCalled(next)
    return out.json.firstCall.args[0]
  }
  const page = (who: string) => sent(getChat(), req(who, { params: { conversationId: SESSION } }))
  const agentPage = (who: string) => sent(getAgentChat(), req(who, { params: { conversationId: SESSION, agentKey: 'agent-1' } }))
  const archive = (who: string) => {
    const session = { _id: SESSION, title: 't', initiator: OWNER, isShared: true, sharedWith: [{ userId: VIEWER }], updatedAt: new Date(), archivedBy: OWNER }
    ;(ChatSession.find as sinon.SinonStub).returns(chain([session]))
    sinon.stub(ChatSession, 'countDocuments').resolves(1)
    ;(ChatSessionMessage.find as sinon.SinonStub).returns(chain([{ sessionId: SESSION, ...asked() }, { sessionId: SESSION, ...engine }]))
    return sent(listArchives(), req(who))
  }
  const runEnd = (who: string) =>
    redactRunConversationFor(
      appConfig,
      viewerOf(who, ORG),
      { _id: SESSION, orgId: ORG, userId: OWNER, initiator: OWNER, messages: [asked(), engine] } as any,
      { citationsDecided: false, checkFailed: false },
    )

  for (const [where, send, kind] of [
    ['the chat page', page, {}],
    ["an agent chat's page", agentPage, { agentKey: 'agent-1' }],
    ['the archive', archive, {}],
    ["a run's end", runEnd, {}],
  ] as const)
    it(`${where} counts an engine's task it leaves out`, async () => {
      expect(await shows(send, engine, kind)).to.deep.equal({ asker: true, member: false })
    })

  for (const [where, send, kind] of [['the chat page', page, {}], ["an agent chat's page", agentPage, { agentKey: 'agent-1' }]] as const)
    it(`${where} shows an answer whose list counted the engine's work, and one whose steps ran nothing`, async () => {
      const counted = { ...engine, sourcesRead: { recordIds: ['rec-ok'], complete: true, callsCounted: true } }
      const card = answerWith({ parts: [{ type: 'approval', interactionId: 'a-1', toolCallId: 't-1', status: 'approved' }, said] })
      for (const row of [counted, card]) expect(await shows(send, row, kind)).to.deep.equal({ asker: true, member: true })
    })

  it('a row without an id is judged by its own steps', async () => {
    const query = { type: 'tool_call', toolCallId: 't1', toolName: 'sql__execute_sql_query', status: 'completed', args: '{}' }
    const queried = answerWith({ _id: undefined, parts: [query, said] })
    const plain = { ...answerWith({ _id: undefined, parts: [{ ...said, content: 'Hello.' }] }), content: 'Hello.' }
    const read = async (...rows: object[]) => {
      sinon.restore()
      stubAccess(['rec-ok'])
      stubConversation([asked(), ...rows])
      return JSON.stringify(await page(VIEWER))
    }
    expect(await read(queried, plain)).to.not.contain('CANARY-98765')
    // First, as an answer that follows a hidden one is hidden with it.
    expect(await read(plain, queried)).to.contain('Hello.').and.not.contain('CANARY-98765')
  })
})
