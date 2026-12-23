import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { setConversationRepository } from '../../../../src/libs/repositories/conversation'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { accessCheckBreakers } from '../../../../src/modules/enterprise_search/utils/access-check-breaker'
import { senderHistoryCheck } from '../../../../src/modules/enterprise_search/utils/own-answers'
import { FakeAIBackend } from '../controller/chat-test-harness'

/** Which of a person's own earlier answers a new turn's model may be given, by the verdict the chat shows them. */

const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const OTHER_ORG = 'aaaaaaaaaaaaaaaaaaaaaaab'
const CHAT = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const DANA = 'd00000000000000000000001'
const CAROL = 'c00000000000000000000002'
const FACT = 'The budget is 4.2M'
const appConfig = {
  aiBackend: 'http://ai.test',
  iamBackend: 'http://iam.test',
  jwtSecret: 'test-jwt-secret',
  scopedJwtSecret: 'test-scoped-secret',
} as never

type Row = Record<string, unknown> & { _id: string; seq: number }
const cite = (recordId: string) => ({ citationId: `c-${recordId}`, citationData: { _id: `c-${recordId}`, chunkIndex: 1, metadata: { recordId } } })
const label = (recordIds: string[], complete = true) => ({
  complete,
  sources: recordIds.map((recordId) => ({ kind: 'indexed', recordId })),
})
const row = (seq: number, messageType: string, content: string, over: Record<string, unknown> = {}): Row => ({
  _id: `${String(seq).padStart(24, '0')}`,
  sessionId: CHAT,
  orgId: ORG,
  seq,
  messageType,
  content,
  citations: [],
  createdAt: new Date(seq),
  ...over,
})
const ask = (seq: number, content: string, over: Record<string, unknown> = {}) => row(seq, 'user_query', content, over)
const answer = (seq: number, content: string, over: Record<string, unknown> = {}) =>
  row(seq, 'bot_response', content, { runId: `run-${String(seq)}`, ...over })

describe("the harness's check of a person's own answers", () => {
  let rows: Row[]
  let readable: string[]
  let removed: string[]
  /** Deleted, whether it is in the trash or gone: the access service says them apart from what is closed. */
  let trashed: string[]
  let accessStatus: number

  beforeEach(() => {
    readable = []
    removed = []
    trashed = []
    accessStatus = 200
    accessCheckBreakers.reset()
    registerAppUpstreams(appConfig)
    const backend = new FakeAIBackend()
    backend.install()
    backend.replyWith(/\/api\/v1\/chat\/records\/access$/, ({ body }) => ({
      status: accessStatus,
      body: {
        accessible: (body.recordIds as string[]).filter((id) => readable.includes(id)),
        deleted: (body.recordIds as string[]).filter((id) => trashed.includes(id)),
        accessibleUrls: [],
        unmatchedUrls: [],
      },
    }))
    setConversationRepository({
      findHarnessSession: async (id: string, orgId: string) =>
        id === CHAT && orgId === ORG ? { session: { userId: DANA }, sessionType: 'chat', nextSeq: 99 } : null,
      listMessages: async (id: string, q: { orgId: string; maxSeq?: number; order?: string; limit?: number }) => {
        const found = rows.filter((r) => id === CHAT && q.orgId === ORG && r.seq <= (q.maxSeq ?? Infinity))
        const ordered = q.order === 'desc' ? [...found].reverse() : found
        return ordered.slice(0, q.limit ?? ordered.length).map((dto) => ({ dto: structuredClone(dto) }))
      },
      listMessagesOfRuns: async (orgId: string, _sessions: string[], runIds: string[]) =>
        rows.filter((r) => orgId === ORG && runIds.includes(String(r.runId))),
      listRedactedRecordIds: async (_orgId: string, ids: string[]) => ids.filter((id) => removed.includes(id)),
    } as never)
  })
  afterEach(() => {
    setConversationRepository()
    registerUpstreams({})
    sinon.restore()
  })

  describe('what a new turn is given of them', () => {
    const check = (over: Record<string, unknown> = {}) =>
      senderHistoryCheck(() => appConfig)({ orgId: ORG, actorId: DANA, sessionId: CHAT, ...over })
    /** The turns given in place of the chat's own; null when nothing is left out. */
    const history = async (over: Record<string, unknown> = {}) => (await check(over))?.withheld?.turns ?? null
    const contents = (turns: Array<Record<string, unknown>> | null) => turns?.map((t) => t.content)

    it('they can open every source: nothing is left out, the turn is admitted as any other', async () => {
      readable = ['rec-1']
      rows = [ask(1, 'budget?'), answer(2, FACT, { citations: [cite('rec-1')], label: label(['rec-1']) })]
      expect(await history()).to.equal(null)
    })

    it('a source they lost: the answer goes with no text, no tool results and no references; the questions stay', async () => {
      rows = [
        ask(1, 'budget?'),
        answer(2, FACT, {
          citations: [cite('rec-1')],
          referenceData: [{ id: 'x', name: FACT }],
          parts: [{ type: 'tool_call', toolCallId: 'c1', toolName: 'search', status: 'completed', resultPreview: FACT }],
        }),
      ]
      const turns = await history()
      expect(contents(turns)).to.deep.equal(['budget?', ''])
      expect(JSON.stringify(turns)).to.not.include('4.2M')
    })

    it('an answer that repeats it and names no source is left out by its label', async () => {
      rows = [
        ask(1, 'budget?'),
        answer(2, FACT, { citations: [cite('rec-1')], label: label(['rec-1']) }),
        ask(3, 'again'),
        answer(4, `Again: ${FACT}`, { label: label(['rec-1']) }),
        ask(5, 'hello'),
        answer(6, 'Hello Dana.', { label: label([]), sourcesGiven: { recordIds: [], complete: true } }),
      ]
      expect(contents(await history())).to.deep.equal(['budget?', '', 'again', '', 'hello', 'Hello Dana.'])
    })

    it('or, with no complete label, because it follows an answer left out', async () => {
      rows = [
        ask(1, 'hello'),
        answer(2, 'Hello Dana.'),
        ask(3, 'budget?'),
        answer(4, FACT, { citations: [cite('rec-1')] }),
        ask(5, 'again'),
        answer(6, `Again: ${FACT}`, { label: label([], false) }),
      ]
      expect(contents(await history())).to.deep.equal(['hello', 'Hello Dana.', 'budget?', '', 'again', ''])
    })

    it('an answer that read a lost source and cites an open one goes with nothing; those after it as their text', async () => {
      readable = ['rec-2']
      rows = [
        ask(1, 'launch date?'),
        answer(2, 'The launch is on 3 May.', {
          citations: [cite('rec-2')],
          label: label(['rec-1', 'rec-2']),
          parts: [{ type: 'tool_call', toolCallId: 'c1', toolName: 'search', status: 'completed', resultPreview: FACT }],
        }),
        ask(3, 'which room?'),
        answer(4, 'Room Birch.', {
          citations: [cite('rec-2')],
          sourcesRead: { recordIds: ['rec-2'], complete: true },
          sourcesGiven: { recordIds: [], complete: true },
          parts: [{ type: 'tool_call', toolCallId: 'c2', toolName: 'search', status: 'completed', resultPreview: 'other rows' }],
        }),
      ]
      const turns = await history()
      expect(contents(turns)).to.deep.equal(['launch date?', '', 'which room?', 'Room Birch.'])
      for (const text of ['4.2M', '3 May', 'other rows']) expect(JSON.stringify(turns)).to.not.include(text)
    })

    it('a check that cannot answer leaves out every answer that used a source', async () => {
      readable = ['rec-1']
      accessStatus = 500
      rows = [ask(1, 'budget?'), answer(2, FACT, { citations: [cite('rec-1')] })]
      expect(contents(await history())).to.deep.equal(['budget?', ''])
    })

    it("another participant's turns are stubs, and the sender's own are named as theirs", async () => {
      rows = [
        ask(1, "Dana's question"),
        answer(2, "Dana's answer", { citations: [cite('rec-9')] }),
        ask(3, 'budget?', { senderId: CAROL }),
        answer(4, FACT, { senderId: CAROL, citations: [cite('rec-1')] }),
      ]
      const turns = (await history({ actorId: CAROL }))!
      const text = JSON.stringify(turns)
      for (const leak of ["Dana's question", "Dana's answer", '4.2M']) expect(text).to.not.include(leak)
      expect(text).to.include('budget?')
      expect(turns.every((t) => t.sender === turns[0]!.sender && t.sender !== undefined)).to.equal(true)
    })

    it('a record that was deleted and removed everywhere leaves nothing out', async () => {
      removed = ['rec-1']
      rows = [ask(1, 'hello'), answer(2, 'Hello Dana.', { label: label(['rec-1']) })]
      expect(await history()).to.equal(null)
    })

    it("in an agent's chat too, a lost source the run read and did not cite leaves the answer out", async () => {
      rows = [ask(1, 'status?'), answer(2, 'All good.', { label: label(['rec-agent']) })]
      expect(contents(await history({ agentKey: 'agent-1' }))).to.deep.equal(['status?', ''])
      expect(contents(await history())).to.deep.equal(['status?', ''])
    })

    it('what a service agent read as itself is not its asker’s to have lost: nothing is left out', async () => {
      const provenance = {
        v: 5,
        direct: { records: [], vrids: [], nodes: [], saVrids: ['rec-agent'], personal: [], agents: [{ key: 'agent-1', kind: 'service' }], chat: [], projects: [], marks: [] },
        parents: [],
        complete: true,
        tagset: 2,
        pub: false,
      }
      rows = [
        ask(1, 'status?'),
        answer(2, 'All good.', { provenance, sourcesRead: { recordIds: ['rec-agent'], complete: true }, sourcesGiven: { recordIds: [], complete: true } }),
      ]
      const checked = await check({ agentKey: 'agent-1' })
      expect(checked?.withheld).to.equal(undefined)
      // The next answer is not judged by it for its asker; for anyone else it counts.
      expect(checked?.given.recordIds).to.deep.equal([])
      expect(checked?.given.read ?? checked?.given.readCut).to.not.equal(undefined)
    })

    it('regenerate: the turn it leaves is no earlier turn, but its lost source still ends an engine’s own conversation', async () => {
      rows = [ask(1, 'hello'), answer(2, 'Hello Dana.'), ask(3, 'budget?'), answer(4, FACT, { citations: [cite('rec-1')] })]
      expect(contents(await history({ leaving: rows[3]!._id }))).to.deep.equal(['hello', 'Hello Dana.'])
      expect(contents(await history())).to.have.length(4)
      // The only answer of the chat, hidden: no turn is left, and that is said, not passed over.
      rows = [ask(1, 'budget?'), answer(2, FACT, { citations: [cite('rec-1')] })]
      expect(await history({ leaving: rows[1]!._id })).to.deep.equal([])
    })

    const NONE = { recordIds: [], complete: true }
    const FROM_1 = { recordIds: ['rec-1'], complete: true }

    it('an answer is told what the answers it is given used, a repeat’s included, though the repeat cites nothing', async () => {
      readable = ['rec-1']
      rows = [
        ask(1, 'budget?'),
        answer(2, FACT, { citations: [cite('rec-1')], sourcesRead: FROM_1, sourcesGiven: NONE, label: label(['rec-1']) }),
      ]
      expect(await check()).to.deep.equal({ given: { recordIds: ['rec-1'], complete: true } })
      rows = [ask(1, 'again'), answer(2, `Again: ${FACT}`, { sourcesRead: NONE, sourcesGiven: FROM_1, label: label([]) })]
      expect((await check())?.given.recordIds).to.deep.equal(['rec-1'])
    })

    it('once the source is lost: the repeat and the repeat of the repeat go with it, an answer given neither stays', async () => {
      rows = [
        ask(1, 'budget?'),
        answer(2, FACT, { citations: [cite('rec-1')], sourcesRead: FROM_1, sourcesGiven: NONE }),
        ask(3, 'in other words'),
        answer(4, `Put differently: ${FACT}`, { sourcesRead: NONE, sourcesGiven: FROM_1 }),
        ask(5, 'as a table'),
        answer(6, `| ${FACT} |`, { sourcesRead: NONE, sourcesGiven: FROM_1 }),
        ask(7, 'a haiku about rain'),
        answer(8, 'Rain on the tin roof.', { sourcesRead: NONE, sourcesGiven: NONE }),
        ask(9, 'make it rhyme'),
        answer(10, 'Rain and pain.', { sourcesRead: NONE, sourcesGiven: NONE }),
      ]
      const checked = await check()
      expect(contents(checked?.withheld?.turns ?? null)).to.deep.equal([
        'budget?', '', 'in other words', '', 'as a table', '', 'a haiku about rain', 'Rain on the tin roof.', 'make it rhyme', 'Rain and pain.',
      ])
      expect(JSON.stringify(checked)).to.not.include('4.2M')
      // Its own answer will have been given only what passed.
      expect(checked?.given).to.deep.equal(NONE)
    })

    it('more sources than can be kept is unknown, never none', async () => {
      readable = ['rec-1']
      rows = [ask(1, 'again'), answer(2, FACT, { sourcesRead: NONE, sourcesGiven: { recordIds: [], readCut: true, complete: false } })]
      expect(contents(await history())).to.deep.equal(['again', ''])
    })

    it('an old chat where nothing is lost: an ordinary turn of the chat, though an answer never recorded what it read', async () => {
      readable = ['rec-1']
      rows = [
        ask(1, 'budget?'),
        answer(2, FACT, {
          citations: [cite('rec-1')],
          sourcesGiven: NONE,
          parts: [{ type: 'tool_call', toolCallId: 'c1', toolName: 'search', status: 'completed', resultPreview: 'other rows' }],
        }),
      ]
      const checked = await check()
      // No turns of its own: the run keeps the chat's workspace, memory and engine. The results stay out of the history
      // the store reads (`asHistory`).
      expect(checked?.withheld).to.equal(undefined)
      expect(checked?.given).to.deep.include({ recordIds: ['rec-1'], readCut: true, complete: true })
      readable = []
      expect(contents(await history())).to.deep.equal(['budget?', ''])
    })

    it('an old answer that cites nothing goes by the records its steps name: left out once one of them is closed', async () => {
      const read = (over: Record<string, unknown>) => ({
        parts: [{ type: 'tool_call', toolCallId: 'c1', toolName: 'knowledgegraph__fetch_record', status: 'completed', ...over }],
      })
      const ID = 'e3a1f0c2-0000-4000-8000-000000000001'
      for (const names of [{ args: JSON.stringify({ record_ids: [ID] }) }, { resultPreview: `Record ID: ${ID}\nName: Plan` }]) {
        rows = [ask(1, 'budget?'), answer(2, FACT, read(names)), ask(3, 'hello'), answer(4, 'Hello Dana.', { sourcesRead: NONE, sourcesGiven: NONE })]
        readable = []
        expect(contents(await history()), JSON.stringify(names)).to.deep.equal(['budget?', '', 'hello', 'Hello Dana.'])
        readable = [ID]
        expect(await history(), JSON.stringify(names)).to.equal(null)
      }
    })

    it('an id its stored text is cut in names nothing: no answer is left out for it', async () => {
      rows = [
        ask(1, 'budget?'),
        answer(2, FACT, {
          parts: [{ type: 'tool_call', toolCallId: 'c1', toolName: 'knowledgegraph__search', status: 'completed', resultPreview: 'Record ID: e3a1f0c2-0000-40…' }],
        }),
      ]
      expect(await history()).to.equal(null)
    })

    it('a regenerate is no stricter than a next turn: the answer it leaves counts for other readers only', async () => {
      readable = ['rec-1', 'rec-2']
      rows = [
        ask(1, 'launch date?'),
        answer(2, '3 May.', { citations: [cite('rec-2')], sourcesRead: { recordIds: ['rec-2'], complete: true }, sourcesGiven: NONE }),
        ask(3, 'budget?'),
        answer(4, FACT, { citations: [cite('rec-1')], sourcesRead: FROM_1, sourcesGiven: NONE }),
      ]
      expect(await check({ leaving: rows[3]!._id })).to.deep.equal({ given: { recordIds: ['rec-2'], read: ['rec-1'], complete: true } })
      rows[3] = row(4, 'error', 'It stopped.', { runId: 'run-4', sourcesGiven: NONE })
      expect((await check({ leaving: rows[3]!._id }))?.withheld).to.equal(undefined)
    })

    it('a run that failed: left out by what it recorded, and no loss when it recorded nothing', async () => {
      const failed = (over: Record<string, unknown>) => row(2, 'error', 'It stopped.', { runId: 'run-2', sourcesGiven: NONE, ...over })
      rows = [ask(1, 'budget?'), failed({ sourcesRead: NONE })]
      expect(await history()).to.equal(null)
      rows = [ask(1, 'budget?'), failed({})]
      expect(await history()).to.equal(null)
      rows = [ask(1, 'budget?'), failed({ sourcesRead: FROM_1 })]
      expect(contents(await history())).to.deep.equal(['budget?', ''])
    })

    it("a chat of another org is not read, and a chat with none of the sender's answers leaves nothing out", async () => {
      rows = [ask(1, 'budget?'), answer(2, FACT, { citations: [cite('rec-1')] })]
      expect(await history({ orgId: OTHER_ORG })).to.equal(null)
      expect(await history({ actorId: CAROL })).to.equal(null)
    })
  })
})
