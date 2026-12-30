import 'reflect-metadata'
import { NO_RECORD_OPTIONS } from '../../../../src/libs/utils/card-options-access'
import { expect } from 'chai'
import sinon from 'sinon'
import { THREAD_LINES_OPEN } from '../../../../src/libs/utils/thread-text'
import { setConversationRepository } from '../../../../src/libs/repositories/conversation'
import { asOfItsOwner } from '../../../../src/libs/repositories/conversation/chat-files'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { accessCheckBreakers } from '../../../../src/modules/enterprise_search/utils/access-check-breaker'
import { liveSourcesFor, ownAnswerCheck, ownBroughtCheck, ownSourceCheck, senderHistoryCheck } from '../../../../src/modules/enterprise_search/utils/own-answers'
import { OwnRunViews, RunningSources } from '../../../../src/modules/agent-harness/application/own-answers'
import type { HarnessRun } from '../../../../src/modules/agent-harness/domain/execution'
import { InMemoryExecutionStore } from '../../../../src/modules/agent-harness/adapters/in-memory-execution-store'
import { RunAdmissionService } from '../../../../src/modules/agent-harness/application/run-admission-service'
import { PINNED_HISTORY_FEATURE, principalRefFor } from '../../../../src/modules/agent-harness/domain/run-spec'
import { fixedRollout, HARNESS_ENABLED } from '../../agent-harness/support/rollout'
import { FakeAIBackend } from '../controller/chat-test-harness'
import { InMemoryArtifactReadAccess } from '../../../../src/modules/agent-harness/adapters/in-memory-artifact-access'
import { InMemoryJournalTail } from '../../../../src/modules/agent-harness/adapters/in-memory-journal-tail'
import { InMemoryPayloadStore } from '../../../../src/modules/agent-harness/adapters/in-memory-journal-store'
import { InMemoryRecordReadAccess } from '../../../../src/modules/agent-harness/adapters/in-memory-record-access'
import { JournalService } from '../../../../src/modules/agent-harness/application/journal-service'
import { RunActivityService } from '../../../../src/modules/agent-harness/application/run-activity-service'
import { RunFollowupsService } from '../../../../src/modules/agent-harness/application/run-followups-service'
import { RunTimelineService } from '../../../../src/modules/agent-harness/application/run-timeline-service'
import { SharedArtifactService } from '../../../../src/modules/agent-harness/application/shared-artifacts'
import { SharedCitationService } from '../../../../src/modules/agent-harness/application/shared-citations'
import type { RunConversationView } from '../../../../src/modules/agent-harness/ports/conversation-reader'
import { type FrameSink, RunStreamService } from '../../../../src/modules/agent-harness/projection/stream-service'
import { configureVisibility, resetVisibility, rowAuthorOf } from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { withoutReadAsAgent } from '../../../../src/modules/agent-harness/domain/sources-read'
import { formatPreviousConversations, redactRunConversationFor } from '../../../../src/modules/enterprise_search/utils/utils'
import { configureHeldSources, historyForModel, messageActor, redactMessagesFor, viewerOf } from '../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { parseSse, readJournal } from '../../../contracts/support/durable'
import { recordCitation, withCitations } from '../../agent-harness/support/citations'
import { testCipher } from '../../agent-harness/support/data-protection'
import { answersWithoutLabels } from '../helpers/unlabelled-store'

/**
 * The two checks the agent harness asks about a person's own answers: which earlier answers a new turn's model may be
 * given, and whether a finished run's answer still shows. Both by the verdict the chat itself shows them.
 */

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
  _id: String(seq).padStart(24, '0'),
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

const NONE = { recordIds: [], complete: true }
const FROM_1 = { recordIds: ['rec-1'], complete: true }
/** `given` as this build stores it, once every answer before it said that no memory reached it. */
const noMemory = (given: object) => ({ ...given, memories: false })
/** What a run writes that it read, with its word that no memory reached it. */
const READ_NONE = { ...NONE, memories: false }
const READ_1 = { ...FROM_1, memories: false }

describe("the harness's checks of a person's own answers", () => {
  let rows: Row[]
  let readable: string[]
  /** Not theirs to open, but published to them. */
  let published: string[]
  let removed: string[]
  /** Deleted, whether it is in the trash or gone: the access service says them apart from what is closed. */
  let trashed: string[]
  let accessStatus: number
  /** Addresses a record they can open is stored at, and those no record is stored at. */
  let pagesOpen: string[]
  let pagesUnknown: string[]
  let backend: FakeAIBackend
  /** Called with the records of every access check, before it answers. */
  let onCheck: (recordIds: string[], agentKey?: string) => void
  /** What the agent `agent-1` can open as itself. */
  let agentOpens: string[]
  /** The chat's own fields beside its owner. */
  let chat: Record<string, unknown>
  let chatId: string

  beforeEach(() => {
    chat = {}
    chatId = CHAT
    readable = []
    published = []
    removed = []
    trashed = []
    accessStatus = 200
    onCheck = () => undefined
    agentOpens = ['rec-agent']
    pagesOpen = []
    pagesUnknown = []
    accessCheckBreakers.reset()
    registerAppUpstreams(appConfig)
    backend = new FakeAIBackend()
    backend.install()
    backend.replyWith(/\/api\/v1\/chat\/records\/access$/, ({ body }) => {
      onCheck(body.recordIds as string[], body.agentKey as string | undefined)
      return {
        status: accessStatus,
        body: {
          ...(body.agentKey !== undefined && { agentKey: body.agentKey }),
          accessible: (body.recordIds as string[]).filter((id) =>
            (body.agentKey === undefined ? readable : body.agentKey === 'agent-1' ? agentOpens : []).includes(id),
          ),
          deleted: (body.recordIds as string[]).filter((id) => trashed.includes(id)),
          published: (body.recordIds as string[]).filter((id) => published.includes(id)),
          accessibleUrls: pagesOpen,
          unmatchedUrls: pagesUnknown,
        },
      }
    })
    setConversationRepository({
      findHarnessSession: async (id: string, orgId: string) =>
        id === chatId && orgId === ORG ? { session: { userId: DANA, ...chat }, sessionType: 'chat', nextSeq: 99 } : null,
      listMessages: async (id: string, q: { orgId: string; maxSeq?: number; order?: string; limit?: number; withSenders?: boolean }) => {
        const found = rows.filter((r) => id === chatId && q.orgId === ORG && r.seq <= (q.maxSeq ?? Infinity))
        const ordered = q.order === 'desc' ? [...found].reverse() : found
        return ordered.slice(0, q.limit ?? ordered.length).map((dto) => ({
          // Named as the store names the rows of a chat that was handed over.
          dto: asOfItsOwner(structuredClone(dto), { ownerId: DANA, handedOver: chat['handedOver'] }, q.withSenders),
        }))
      },
      listMessagesOfRuns: async (orgId: string, _sessions: string[], runIds: string[]) =>
        rows.filter((r) => orgId === ORG && runIds.includes(String(r.runId))),
      listLabelledAnswers: answersWithoutLabels,
      listRedactedRecordIds: async (_orgId: string, ids: string[]) => ids.filter((id) => removed.includes(id)),
    } as never)
  })
  afterEach(() => {
    configureHeldSources(undefined)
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

    describe('a question of another person that no sender names, in a history an answer is left out of', () => {
      const EXCERPT = 'The merger closes in May'
      const lost = [ask(1, 'budget?', { authorUserId: DANA }), answer(2, FACT, { requestedBy: DANA, citations: [cite('rec-1')] })]
      /** CAROL's turn, whose source is open to everyone here. */
      const carols = (names: { asked: Record<string, unknown>; answered: Record<string, unknown> }) => [
        ask(3, `Quoted excerpt:\n"""\n${EXCERPT}\n"""\n\nIs that settled?`, names.asked),
        answer(4, 'It is settled.', { ...names.answered, citations: [cite('rec-2')] }),
      ]
      const named = { asked: { authorUserId: CAROL }, answered: { requestedBy: CAROL } }
      const expectNoneOf = (turns: Array<Record<string, unknown>> | null, hidden: string[]) => {
        expect(turns).to.not.equal(null)
        for (const text of hidden) expect(JSON.stringify(turns)).to.not.include(text)
      }
      const CAROLS = [EXCERPT, 'Is that settled?', 'It is settled.']

      beforeEach(() => {
        readable = ['rec-2']
      })

      it("a shared chat: its owner's run is given a stub in place of the whole turn", async () => {
        rows = [...lost, ...carols(named), ask(5, 'hello', { authorUserId: DANA }), answer(6, 'Hello Dana.', { requestedBy: DANA })]
        const turns = await history()
        expectNoneOf(turns, [...CAROLS, '4.2M'])
        expect(contents(turns)).to.include.members(['budget?', 'hello'])
      })

      it("a shared chat: a participant's run is given none of the others' turns, and their own", async () => {
        const EVE = 'e00000000000000000000003'
        rows = [
          ...lost,
          ...carols(named),
          ask(5, 'and the launch?', { senderId: EVE }),
          answer(6, 'The launch is on 3 May.', { senderId: EVE, citations: [cite('rec-1')] }),
        ]
        const turns = await history({ actorId: EVE })
        expectNoneOf(turns, [...CAROLS, 'budget?', '4.2M', '3 May'])
        expect(contents(turns)).to.include('and the launch?')
      })

      it('where the closed source is that of the turn itself: a stub too, and the rest of the chat as it is', async () => {
        readable = ['rec-1']
        rows = [...lost, ...carols(named)]
        const turns = await history()
        expectNoneOf(turns, CAROLS)
        expect(contents(turns)).to.include('budget?')
      })
    })

    describe('a new question the harness runs, after the source of the first answer was closed', () => {
      const picked = { appliedFilters: { kb: [{ id: 'kb-1', name: 'Plans', nodeType: 'kb', mentioned: false }] } }
      const none = { recordIds: [], complete: true }
      /** The run admitted for a third question of a chat whose first two are asked with `first` and `second`. */
      const third = async (first: Record<string, unknown>, second: Record<string, unknown>) => {
        const executions = new InMemoryExecutionStore()
        const service = new RunAdmissionService({
          store: executions,
          rollout: fixedRollout(() => ({ ...HARNESS_ENABLED, harnessMajor: 2 })),
          senderHistory: () => senderHistoryCheck(() => appConfig),
        })
        const submit = async (query: string, sessionId?: string) => {
          const outcome = await service.submit({
            orgId: ORG,
            actorId: DANA,
            idempotencyKey: `k-${query}`,
            deadlineMs: 9_000,
            input: { query, recordIds: [], filters: {}, attachments: [], model: { chatMode: 'auto' } },
            ...(sessionId !== undefined && { sessionId }),
          })
          if (outcome.route !== 'durable') expect.fail('expected durable')
          return outcome.admission
        }
        const { run, sessionId } = await submit('budget?')
        await executions.control({
          orgId: ORG,
          runId: run.runId,
          expectedRevision: (await executions.get(ORG, run.runId))!.revision,
          action: 'cancel',
          by: principalRefFor(DANA),
          commandId: 'end-1',
          dispatchCommandId: 'end-1:dispatch',
        })
        chatId = sessionId
        rows = [
          ask(1, 'budget?', first),
          answer(2, FACT, { citations: [cite('rec-1')], sourcesRead: { recordIds: ['rec-1'], complete: true }, sourcesGiven: none }),
          ask(3, 'in other words', second),
          answer(4, `Put differently: ${FACT}`, { sourcesRead: none, sourcesGiven: { recordIds: ['rec-1'], complete: true } }),
        ]
        return (await submit('what was the budget?', sessionId)).run
      }

      for (const [sent, first, second] of [
        ['sources picked in both', picked, picked],
        ['no source picked in the second', picked, {}],
        ['none picked at all', {}, {}],
      ] as const) {
        it(`${sent}: its model is given neither answer, and nothing else of the chat`, async () => {
          const run = await third(first, second)
          expect(contents(run.input?.previousConversations ?? null)).to.deep.equal(['budget?', '', 'in other words', ''])
          expect(run.requires?.features).to.include(PINNED_HISTORY_FEATURE)
          expect(run.sourcesGiven).to.deep.include(none)
        })
      }

      it('while the source is open, the turn is an ordinary one, told what both used', async () => {
        readable = ['rec-1', 'kb-1']
        const run = await third(picked, {})
        expect(run.requires?.features).to.not.include(PINNED_HISTORY_FEATURE)
        expect(run.sourcesGiven?.recordIds).to.deep.equal(['rec-1'])
      })

      it("the check of the history took all its time and no run's journal answers: the turn goes on, marked as one a memory may have reached", async () => {
        readable = ['rec-1', 'kb-1']
        const clock = sinon.useFakeTimers({ now: Date.now(), toFake: ['Date'] })
        onCheck = () => clock.tick(5_001)
        let asked = 0
        configureHeldSources(undefined, () => {
          asked += 1
          return new Promise<never>(() => undefined)
        })
        const run = await third(picked, {})
        expect(run.sourcesGiven?.memories).to.equal(true)
        expect(asked, 'journals asked past the deadline').to.equal(0)
      })
    })

    describe("another person's answers in a chat that is the sender's alone", () => {
      const byCarol = { requestedBy: CAROL, copied: true }
      const copy = (names: Record<string, unknown> = byCarol) => [
        ask(1, 'budget?', names),
        answer(2, FACT, { ...names, citations: [cite('rec-1')], label: label(['rec-1']), sourcesRead: FROM_1, sourcesGiven: NONE }),
        ask(3, 'which room?', names),
        answer(4, 'Room Birch.', {
          ...names,
          citations: [cite('rec-2')],
          label: label(['rec-2']),
          sourcesRead: { recordIds: ['rec-2'], complete: true },
          sourcesGiven: NONE,
        }),
      ]

      it('a copy where every source is open: an ordinary turn, told what each of them used', async () => {
        readable = ['rec-1', 'rec-2']
        rows = copy()
        const checked = await check()
        expect(checked?.withheld).to.equal(undefined)
        expect(checked?.given.recordIds).to.have.members(['rec-1', 'rec-2'])
      })

      it('a copy where a source is closed: that answer goes with nothing, an open one as its text', async () => {
        readable = ['rec-2']
        rows = copy()
        const checked = await check()
        expect(contents(checked?.withheld?.turns ?? null)).to.deep.equal(['budget?', '', 'which room?', 'Room Birch.'])
        expect(JSON.stringify(checked)).to.not.include('4.2M')
        expect(checked?.given.recordIds).to.deep.equal(['rec-2'])
        readable = []
        expect((await check())?.withheld?.key).to.not.equal(checked?.withheld?.key)
      })

      for (const [what, given] of [['its list names that source', FROM_1], ['it has no list', undefined]] as const)
        it(`a copy where a source is closed: the next answer goes too when ${what}`, async () => {
          readable = ['rec-2']
          rows = copy()
          Object.assign(rows[3] as Row, { sourcesGiven: given })
          const checked = await check()
          expect(contents(checked?.withheld?.turns ?? null)).to.deep.equal(['budget?', '', 'which room?', ''])
          expect(checked?.given.recordIds).to.deep.equal([])
        })

      it("the sender's repeat of it goes with it", async () => {
        readable = ['rec-2']
        rows = [
          ...copy(),
          ask(5, 'the budget again'),
          answer(6, `Again: ${FACT}`, { label: label([]), sourcesGiven: { recordIds: ['rec-1', 'rec-2'], complete: true } }),
        ]
        const checked = await check()
        expect(contents(checked?.withheld?.turns ?? null)).to.deep.equal(['budget?', '', 'which room?', 'Room Birch.', 'the budget again', ''])
        expect(checked?.given.recordIds).to.deep.equal(['rec-2'])
      })

      it('a Compare branch keeps who sent a turn, and is judged the same', async () => {
        chat = { compareOf: 'eeeeeeeeeeeeeeeeeeeeeeee' }
        readable = ['rec-2']
        rows = copy({ senderId: CAROL })
        expect(contents(await history())).to.deep.equal(['budget?', '', 'which room?', 'Room Birch.'])
        readable = ['rec-1', 'rec-2']
        expect(await history()).to.equal(null)
      })

      it('a chat others take part in: their turns are stubs there, so a source of theirs is no loss', async () => {
        rows = [...copy({ senderId: CAROL }), ask(5, 'hello'), answer(6, 'Hello Dana.', { label: label([]) })]
        expect(await history()).to.equal(null)
      })
    })

    describe("a question that names somebody else, in the owner's chat, once a source of the owner's is lost", () => {
      const QUOTED = 'about "the offer is 9M": is it final?'
      const turns = async (names: Record<string, unknown>) => {
        readable = ['rec-2']
        rows = [ask(1, 'budget?'), answer(2, FACT, { citations: [cite('rec-1')] }), ask(3, QUOTED, names)]
        return JSON.stringify(await history())
      }

      it("a collaborator's from the classic loop, which names no sender on it, is a stub", async () => {
        for (const names of [{ requestedBy: CAROL }, { authorUserId: CAROL }]) {
          const given = await turns(names)
          expect(given).to.include('budget?').and.not.include('9M')
        }
      })

      it('the same with the owner named as asker or author stays theirs', async () => {
        for (const names of [{ requestedBy: DANA }, { authorUserId: DANA }]) expect(await turns(names)).to.include('9M')
      })

      it('an old one that names nobody stays theirs', async () => {
        expect(await turns({})).to.include('9M')
      })

      it('one the chat was copied with stays part of it', async () => {
        expect(await turns({ requestedBy: CAROL, copied: true })).to.include('9M')
      })
    })

    describe("which other participants' answers the chat shows its sender", () => {
      const shared = () => [
        ask(1, 'budget?', { senderId: CAROL }),
        answer(2, FACT, { senderId: CAROL, requestedBy: CAROL, citations: [cite('rec-1')], label: label(['rec-1']), sourcesRead: FROM_1, sourcesGiven: NONE }),
        ask(3, 'hello', { senderId: CAROL }),
        answer(4, 'Hello.', { senderId: CAROL, requestedBy: CAROL, label: label([]), sourcesRead: NONE, sourcesGiven: NONE }),
        ask(5, 'and mine?'),
        answer(6, 'Yours too.', { label: label([]), sourcesRead: NONE, sourcesGiven: NONE }),
      ]

      it('all of them while every source is open to them', async () => {
        readable = ['rec-1']
        rows = shared()
        const checked = await check()
        expect(checked?.shownRuns).to.deep.equal(['run-2', 'run-4'])
        expect(checked).to.not.have.property('unchecked')
      })

      it('not one whose source is closed to them, and the check answered', async () => {
        rows = shared()
        const checked = await check()
        expect(checked?.shownRuns).to.deep.equal(['run-4'])
        expect(checked).to.not.have.property('unchecked')
      })

      it('not the answer that is asked again, nor what follows it: only the turns the new one is given', async () => {
        readable = ['rec-1']
        rows = shared()
        expect((await check({ leaving: rows[3]!._id }))?.shownRuns).to.deep.equal(['run-2'])
        expect((await check({ leaving: rows[1]!._id }))?.shownRuns).to.deep.equal([])
        readable = []
        expect((await check({ leaving: rows[5]!._id }))?.shownRuns).to.deep.equal(['run-4'])
      })

      it('asked again, a question that repeats what its thread said: not all of it is named', async () => {
        const known = { label: label([]), sourcesRead: NONE, sourcesGiven: NONE }
        for (const [query, cut] of [[`${THREAD_LINES_OPEN}\nBot: 40.`, true], ['And now?', undefined]] as const) {
          rows = [ask(1, 'hi'), answer(2, 'Hello.', known), ask(3, query), answer(4, 'Forty.', known)]
          expect((await check({ leaving: rows[3]!._id }))?.given.readCut, query).to.equal(cut)
          expect((await check())?.given.readCut, query).to.equal(undefined)
        }
      })

      describe('a run that wrote more than one row', () => {
        const hers = { senderId: CAROL, requestedBy: CAROL, runId: 'run-b' }
        const card = (seq: number) => row(seq, 'tool_call', 'Which plan?', { ...hers, tools: [{ toolName: 'ask_user_question', toolCallId: 'ask-1' }] })
        const open = (seq: number, over: Record<string, unknown> = {}) =>
          answer(seq, 'Plan B.', { ...hers, label: label([]), sourcesRead: READ_NONE, sourcesGiven: noMemory(NONE), ...over })
        const closed = (seq: number, over: Record<string, unknown> = {}) =>
          answer(seq, FACT, { ...hers, label: label(['rec-1']), sourcesRead: READ_1, sourcesGiven: noMemory(NONE), citations: [cite('rec-1')], ...over })
        /** An answer whose question picked a source closed to the reader: only the page holds back what follows it. */
        const filtered = () => [
          ask(1, 'budget?', { senderId: CAROL, appliedFilters: { kb: [{ id: 'kb-1', name: 'Plans', nodeType: 'kb', mentioned: true }] } }),
          answer(2, 'It is 4.2M.', { senderId: CAROL, requestedBy: CAROL, label: label([]), sourcesRead: READ_NONE, sourcesGiven: NONE }),
        ]

        beforeEach(() => configureHeldSources(undefined, async () => false))

        it('with a card on the page beside an answer the page holds back: not given', async () => {
          rows = [...filtered(), ask(3, 'and the plan?', { senderId: CAROL }), card(4), open(5, { sourcesRead: NONE, sourcesGiven: undefined }), ask(6, 'mine')]
          expect((await check())?.shownRuns).to.deep.equal([])
        })

        for (const [order, made] of [
          ['the open one first', () => [open(2), closed(3)]],
          ['the closed one first', () => [closed(2), open(3)]],
        ] as const)
          it(`with two answers, one closed to the reader, ${order}: not given; given once both are open`, async () => {
            rows = [ask(1, 'the plan?', { senderId: CAROL }), ...made(), ask(4, 'mine')]
            expect((await check())?.shownRuns).to.deep.equal([])
            readable = ['rec-1']
            expect(new Set((await check())?.shownRuns)).to.deep.equal(new Set(['run-b']))
          })

        for (const [what, made] of [
          ['alone', () => [open(2, { messageType: 'error' })]],
          ['before an answer the page shows', () => [open(2, { messageType: 'error' }), open(3)]],
        ] as const)
          it(`with a failed answer ${what}: not given, as the page says only that it failed`, async () => {
            rows = [ask(1, 'the plan?', { senderId: CAROL }), ...made(), ask(4, 'mine')]
            expect((await check())?.shownRuns).to.deep.equal([])
          })

        it('with a card and an answer the page shows: given', async () => {
          rows = [ask(1, 'the plan?', { senderId: CAROL }), card(2), open(3), ask(4, 'mine')]
          expect((await check())?.shownRuns).to.deep.equal(['run-b'])
        })

        it('with a card alone, still waiting: not given', async () => {
          rows = [ask(1, 'the plan?', { senderId: CAROL }), card(2)]
          expect((await check())?.shownRuns).to.deep.equal([])
        })

        it("an answer the page holds back is no part of what the reader's own next answer was given", async () => {
          readable = ['rec-1']
          rows = [...filtered(), ask(3, 'and?', { senderId: CAROL }), closed(4, { sourcesRead: FROM_1, sourcesGiven: undefined }), ask(5, 'mine')]
          const checked = await check()
          expect(checked?.shownRuns).to.deep.equal([])
          expect(checked?.given.recordIds).to.deep.equal([])
        })
      })

      describe("an answer whose earlier one's run is asked whether a memory reached it", () => {
        const hers = { senderId: CAROL, requestedBy: CAROL }
        beforeEach(() => {
          rows = [
            ask(1, 'and before?', { senderId: CAROL }),
            answer(2, 'Before.', { ...hers, runId: 'run-a', sourcesRead: NONE, sourcesGiven: NONE }),
            ask(3, 'the plan?', { senderId: CAROL }),
            answer(4, 'Plan B.', { ...hers, runId: 'run-b', sourcesRead: READ_NONE, sourcesGiven: NONE }),
            ask(5, 'mine'),
          ]
        })
        afterEach(() => configureHeldSources(undefined))

        it('no memory did: both are given', async () => {
          configureHeldSources(undefined, async () => false)
          const checked = await check()
          expect(new Set(checked?.shownRuns)).to.deep.equal(new Set(['run-a', 'run-b']))
          expect(checked).to.not.have.property('unchecked')
        })

        it('one did: neither is given, for certain', async () => {
          configureHeldSources(undefined, async () => true)
          const checked = await check()
          expect(checked?.shownRuns).to.deep.equal([])
          expect(checked).to.not.have.property('unchecked')
        })

        it('it gives no answer at once: neither is given, and the check says it could not tell', async () => {
          configureHeldSources(undefined, async () => { throw new Error('journal down') })
          const checked = await check()
          expect(checked?.shownRuns).to.deep.equal([])
          expect(checked?.unchecked).to.equal(true)
        })
      })

      it("what lies before the answers can't be read for the page: none of the others' is given, and the check says it could not tell", async () => {
        rows = [ask(1, 'the plan?', { senderId: CAROL }), answer(2, 'Plan B.', { senderId: CAROL, requestedBy: CAROL, label: label([]), sourcesRead: READ_NONE, sourcesGiven: noMemory(NONE) }), ask(3, 'mine')]
        expect((await check())?.shownRuns).to.deep.equal(['run-2'])
        configureVisibility({ appConfig: () => appConfig, rowsUpTo: async () => { throw new Error('store down') } })
        const checked = await check()
        resetVisibility()
        expect(checked?.shownRuns).to.deep.equal([])
        expect(checked?.unchecked).to.equal(true)
      })

      it('says so when the access service does not answer', async () => {
        accessStatus = 503
        rows = shared()
        const checked = await check()
        expect(checked?.shownRuns).to.not.include('run-2')
        expect(checked?.unchecked).to.equal(true)
      })
    })

    describe('a chat that was handed over to its sender', () => {
      const of = (recordId: string) => ({
        citations: [cite(recordId)],
        label: label([recordId]),
        sourcesRead: { recordIds: [recordId], complete: true },
        sourcesGiven: NONE,
      })
      beforeEach(() => {
        chat = { handedOver: [{ from: CAROL, seq: 2 }] }
        rows = [
          ask(1, 'budget?'),
          answer(2, FACT, of('rec-1')),
          ask(3, 'which room?'),
          answer(4, 'Room Birch.', of('rec-2')),
        ]
      })

      it("a source of the earlier owner's is no loss of theirs: an ordinary turn", async () => {
        readable = ['rec-2']
        const checked = await check()
        expect(checked?.withheld).to.equal(undefined)
      })

      it("a source of their own they lost: the earlier owner's turn is a stub, not words of theirs", async () => {
        readable = ['rec-1']
        const turns = await history()
        expect(JSON.stringify(turns)).to.not.include('budget?').and.not.include('4.2M').and.not.include('Birch')
        expect(contents(turns)?.slice(-2)).to.deep.equal(['which room?', ''])
      })
    })

    describe('beside what the page shows, with the harness on and off', () => {
      const handedOver = [{ from: CAROL, seq: 2 }]
      const note = (partAuthorId: unknown) => ({ copied: true, metadata: { partAuthorId } })
      /** Whose the first turn is, and what its chat keeps of it. */
      const WHOSE: Array<[string, Record<string, unknown>, Record<string, unknown>]> = [
        ["an earlier owner's, naming nobody", {}, { handedOver }],
        ["an earlier owner's, naming them", { requestedBy: CAROL }, { handedOver }],
        ["another participant's, naming them as its sender", { senderId: CAROL }, {}],
        ["a copy of another person's, naming them", { copied: true, requestedBy: CAROL }, {}],
        ['a copy with only a note of who said it', note(CAROL), {}],
        ['a copy noted as nobody’s', note(null), {}],
        ['an older copy with neither a name nor a note', { copied: true }, {}],
      ]
      const READS: Array<[string, Record<string, unknown>]> = [
        ['a closed record and says so', { sourcesRead: { recordIds: ['rec-9'], complete: true } }],
        ['a closed record as the agent', { sourcesRead: { recordIds: ['rec-9'], complete: true, asAgent: true } }],
        ['more than it says', { sourcesRead: { recordIds: [], complete: false } }],
        ['nothing it says', {}],
      ]
      for (const [whose, over, of] of WHOSE)
        for (const [what, read] of READS)
          for (const citations of [[], [cite('rec-9')]])
            it(`${whose}, whose run read ${what}${citations.length > 0 ? ', cited' : ''}`, async () => {
              chat = of
              // An answer with no list: its run's journal says that no memory reached it.
              configureHeldSources(undefined, async () => false)
              readable = ['rec-1']
              rows = [
                ask(1, 'theirs?', over),
                // A copy of another person's answer never keeps that its run read as the agent.
                answer(2, FACT, { ...over, ...read, ...(over['copied'] === true && 'sourcesRead' in read && { sourcesRead: withoutReadAsAgent(read['sourcesRead']) }), citations }),
                ask(3, 'mine?', { authorUserId: DANA }),
                answer(4, 'It is open.', { requestedBy: DANA, citations: [cite('rec-1')], sourcesRead: FROM_1, sourcesGiven: NONE }),
              ]
              const viewer = viewerOf(DANA, ORG)
              const stored = (withSenders: boolean) =>
                rows.map((r) => asOfItsOwner(structuredClone(r), { ownerId: DANA, handedOver: chat['handedOver'] }, withSenders)) as never[]
              const answersIn = (all: ReadonlyArray<{ content?: unknown }>) =>
                [FACT, 'It is open.'].filter((words) => all.some((t) => t.content === words))

              const page = await redactMessagesFor(appConfig, viewer, stored(false), (m) => rowAuthorOf(m as never, messageActor(m as never, DANA)), { whole: true })
              const shown = answersIn(page.filter((m) => (m as { answerHidden?: unknown }).answerHidden === undefined))
              const off = answersIn(formatPreviousConversations((await historyForModel(appConfig, viewer, stored(true), undefined, { agentKey: undefined, ownerId: DANA })) as never, NO_RECORD_OPTIONS) as never)
              const checked = await check()
              // An ordinary turn is given the chat as it is, another sender's turns as stubs.
              const on = answersIn((checked?.withheld?.turns ?? formatPreviousConversations(stored(true), NO_RECORD_OPTIONS)) as never)

              // An answer from before one said what its run read is judged by what it cites, for every reader: the page
              // shows this one. To the model it is another person's turn, with the harness on and off.
              const isOlder = 'handedOver' in of && Object.keys(read).length === 0 && citations.length === 0
              if (isOlder) expect(shown, 'the page shows it').to.include(FACT)
              if (citations.length > 0) expect(shown, 'the page leaves out what cites a closed record').to.not.include(FACT)
              expect(shown, 'the page').to.include('It is open.')
              expect(off, 'off').to.deep.equal(['It is open.'])
              expect(on, 'on').to.deep.equal(['It is open.'])
            })
    })

    it('a record that was deleted and removed everywhere leaves nothing out for the answer it emptied', async () => {
      removed = ['rec-1']
      rows = [ask(1, 'hello'), answer(2, '', { sourceRemoved: true, label: label(['rec-1']) })]
      expect(await history()).to.equal(null)
    })

    it('an answer that kept its words is left out once such a record is gone, though the chat may still show it', async () => {
      removed = ['rec-1']
      readable = ['rec-2']
      for (const over of [
        { label: label(['rec-1']) },
        { citations: [cite('rec-2')], sourcesRead: { recordIds: ['rec-1', 'rec-2'], complete: true } },
      ]) {
        rows = [ask(1, 'hello'), answer(2, 'Hello Dana.', over)]
        expect(contents(await history()), JSON.stringify(over)).to.deep.equal(['hello', ''])
      }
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

    it('once the agent itself can no longer open it, the answer and its repeat go with nothing; back with the access', async () => {
      const read = { recordIds: ['rec-agent'], complete: true, memories: false, asAgent: true }
      const used = { recordIds: [], read: ['rec-agent'], asAgents: [{ agentKey: 'agent-1', recordIds: ['rec-agent'] }], complete: true }
      rows = [
        ask(1, 'budget?'),
        answer(2, FACT, { sourcesRead: read, sourcesGiven: { recordIds: [], complete: true } }),
        ask(3, 'again'),
        answer(4, `Again: ${FACT}`, { sourcesRead: READ_NONE, sourcesGiven: used }),
      ]
      expect((await check({ agentKey: 'agent-1' }))?.given).to.deep.equal(noMemory(used))
      agentOpens = []
      expect(contents(await history({ agentKey: 'agent-1' }))).to.deep.equal(['budget?', '', 'again', ''])
      agentOpens = ['rec-agent']
      expect(await history({ agentKey: 'agent-1' })).to.equal(null)
    })

    it('says so when what the agent can open gets no answer, though the check for the sender does', async () => {
      const read = { recordIds: ['rec-agent'], complete: true, asAgent: true }
      rows = [ask(1, 'budget?'), answer(2, FACT, { sourcesRead: read, sourcesGiven: { recordIds: [], complete: true } })]
      expect(await check({ agentKey: 'agent-1' })).to.not.have.property('unchecked')
      onCheck = (_ids, agentKey) => {
        accessStatus = agentKey === undefined ? 200 : 503
      }
      const checked = await check({ agentKey: 'agent-1' })
      expect(contents(checked?.withheld?.turns ?? null)).to.deep.equal(['budget?', ''])
      expect(checked?.unchecked).to.equal(true)
    })

    it('an older stopped answer that kept only its steps, results included, goes while the agent can open what they name', async () => {
      const parts = [{ type: 'tool_call', toolCallId: 'c1', toolName: 'retrieval_search', status: 'completed', resultPreview: 'Record ID: rec-agent\nBudget' }]
      rows = [ask(1, 'budget?'), answer(2, FACT, { status: 'stopped', sourcesGiven: { recordIds: [], complete: true }, parts })]
      expect(await history({ agentKey: 'agent-1' })).to.equal(null)
      agentOpens = []
      expect(contents(await history({ agentKey: 'agent-1' }))).to.deep.equal(['budget?', ''])
    })

    it('an answer cut off before its end goes while the agent can open what its run had read', async () => {
      const parts = [{ type: 'tool_call', toolCallId: 'c1', toolName: 'retrieval_search', status: 'completed', resultSummary: '3 blocks' }]
      const sourcesRead = { recordIds: ['rec-agent'], complete: false, asAgent: true }
      rows = [ask(1, 'budget?'), answer(2, FACT, { status: 'stopped', sourcesRead, sourcesGiven: { recordIds: [], complete: true }, parts })]
      expect(await history({ agentKey: 'agent-1' })).to.equal(null)
      agentOpens = []
      expect(contents(await history({ agentKey: 'agent-1' }))).to.deep.equal(['budget?', ''])
    })

    describe('what its question picks', () => {
      const picks = { filters: { kb: ['kb-1', 'kb-2'] } }
      const given = async (over: Record<string, unknown>) => (await check(over))?.given

      it('a source closed to its sender now is told apart, in a new chat and in the next turn; one that is open is not', async () => {
        readable = ['kb-2']
        rows = []
        expect(await given({ sessionId: undefined, picks })).to.deep.equal({ ...NONE, unopened: ['kb-1'] })
        rows = [ask(1, 'hello'), answer(2, 'Hello Dana.', { sourcesRead: READ_NONE, sourcesGiven: NONE })]
        expect(await given({ picks })).to.deep.equal(noMemory({ ...NONE, unopened: ['kb-1'] }))
        expect(await given({})).to.deep.equal(noMemory(NONE))
      })

      it('one searched that the question does not show counts, in a new chat and in the next turn', async () => {
        const hidden = { appliedFilters: { kb: [] }, ...picks }
        readable = ['kb-2']
        rows = []
        expect(await given({ sessionId: undefined, picks: hidden })).to.deep.equal({ ...NONE, picked: ['kb-2'], unopened: ['kb-1'] })
        rows = [ask(1, 'hello'), answer(2, 'Hello Dana.', { sourcesRead: READ_NONE, sourcesGiven: NONE })]
        expect(await given({ picks: hidden })).to.deep.equal(noMemory({ ...NONE, picked: ['kb-2'], unopened: ['kb-1'] }))
      })

      it('so does a record named beside the filters', async () => {
        readable = []
        rows = []
        const named = { appliedFilters: { kb: [] }, filters: {}, recordIds: ['rec-9'] }
        expect(await given({ sessionId: undefined, picks: named })).to.deep.equal({ ...NONE, unopened: ['rec-9'] })
      })

      it("an agent's own source its question shows as not named by its asker does not count", async () => {
        readable = []
        rows = []
        const node = { id: 'folder-1', name: 'Plans', nodeType: 'folder', mentioned: false }
        const own = { appliedFilters: { kb: [], recordGroups: [node] }, filters: { kb: [], recordGroups: ['folder-1'] } }
        expect(await given({ sessionId: undefined, agentKey: 'agent-1', picks: own })).to.deep.equal(NONE)
      })

      it('a regenerate goes by what its stored question picked', async () => {
        const appliedFilters = { kb: [{ id: 'kb-1', name: 'Plans', nodeType: 'kb' }] }
        rows = [ask(1, 'budget?', { appliedFilters }), answer(2, 'Nothing found.', { sourcesRead: NONE, sourcesGiven: { ...NONE, unopened: ['kb-1'] } })]
        expect((await given({ leaving: rows[1]!._id }))?.unopened).to.deep.equal(['kb-1'])
        readable = ['kb-1']
        expect(await given({ leaving: rows[1]!._id })).to.not.have.property('unopened')
      })

      it('a regenerate goes by the sources it is sent with too', async () => {
        const appliedFilters = { kb: [{ id: 'kb-2', name: 'Plans', nodeType: 'kb' }] }
        rows = [ask(1, 'budget?', { appliedFilters }), answer(2, 'Nothing found.', { sourcesRead: NONE, sourcesGiven: NONE })]
        readable = ['kb-2']
        expect((await given({ leaving: rows[1]!._id, picks }))?.unopened).to.deep.equal(['kb-1'])
        readable = ['kb-1', 'kb-2']
        expect((await given({ leaving: rows[1]!._id, picks }))?.picked).to.deep.equal(['kb-1'])
      })

      it('so does one in a chat whose earlier answer they lost', async () => {
        readable = ['kb-1', 'kb-2']
        rows = [
          ask(1, 'budget?'),
          answer(2, FACT, { citations: [cite('rec-1')], sourcesRead: FROM_1, sourcesGiven: NONE }),
          ask(3, 'and the plans?'),
          answer(4, 'Nothing found.', { sourcesRead: NONE, sourcesGiven: NONE }),
        ]
        const checked = await check({ leaving: rows[3]!._id, picks })
        expect(checked?.withheld).to.not.equal(undefined)
        expect(checked?.given.picked).to.deep.equal(['kb-1', 'kb-2'])
      })

      it('a check that cannot answer says nothing of them, so they count', async () => {
        accessStatus = 500
        rows = []
        expect(await given({ sessionId: undefined, picks })).to.deep.equal(NONE)
      })
    })

    it('regenerate: the turn it leaves is no earlier turn, but its lost source still ends an engine’s own conversation', async () => {
      rows = [ask(1, 'hello'), answer(2, 'Hello Dana.'), ask(3, 'budget?'), answer(4, FACT, { citations: [cite('rec-1')] })]
      expect(contents(await history({ leaving: rows[3]!._id }))).to.deep.equal(['hello', 'Hello Dana.'])
      expect(contents(await history())).to.have.length(4)
      // The only answer of the chat, hidden: no turn is left, and that is said, not passed over.
      rows = [ask(1, 'budget?'), answer(2, FACT, { citations: [cite('rec-1')] })]
      expect(await history({ leaving: rows[1]!._id })).to.deep.equal([])
    })

    it('an answer is told what the answers it is given used, a repeat’s included, though the repeat cites nothing', async () => {
      readable = ['rec-1']
      rows = [
        ask(1, 'budget?'),
        answer(2, FACT, { citations: [cite('rec-1')], sourcesRead: FROM_1, sourcesGiven: NONE, label: label(['rec-1']) }),
      ]
      expect(await check()).to.deep.equal({ given: noMemory(FROM_1), shownRuns: [], through: rows.at(-1)!.seq })
      rows = [ask(1, 'again'), answer(2, `Again: ${FACT}`, { sourcesRead: NONE, sourcesGiven: FROM_1, label: label([]) })]
      expect((await check())?.given.recordIds).to.deep.equal(['rec-1'])
    })

    it('an answer that shows no source tells the next one what its run read, whatever its question picked', async () => {
      readable = ['rec-1', 'kb-1']
      const picked = { appliedFilters: { kb: [{ id: 'kb-1', name: 'Plans', nodeType: 'kb', mentioned: false }] } }
      rows = [ask(1, 'budget?', picked), answer(2, FACT, { sourcesRead: FROM_1, sourcesGiven: NONE, label: label(['rec-1']) })]
      expect(await check()).to.deep.equal({ given: noMemory({ ...FROM_1, picked: ['kb-1'] }), shownRuns: [], through: rows.at(-1)!.seq })
      readable = ['kb-1']
      expect(contents(await history())).to.deep.equal(['budget?', ''])
    })

    it('once the source is lost: the repeat and the repeat of the repeat go with it, an answer given neither stays', async () => {
      rows = [
        ask(1, 'budget?'),
        answer(2, FACT, { citations: [cite('rec-1')], sourcesRead: READ_1, sourcesGiven: NONE }),
        ask(3, 'in other words'),
        answer(4, `Put differently: ${FACT}`, { sourcesRead: READ_NONE, sourcesGiven: FROM_1 }),
        ask(5, 'as a table'),
        answer(6, `| ${FACT} |`, { sourcesRead: READ_NONE, sourcesGiven: FROM_1 }),
        ask(7, 'a haiku about rain'),
        answer(8, 'Rain on the tin roof.', { sourcesRead: READ_NONE, sourcesGiven: NONE }),
        ask(9, 'make it rhyme'),
        answer(10, 'Rain and pain.', { sourcesRead: READ_NONE, sourcesGiven: NONE }),
      ]
      const checked = await check()
      expect(contents(checked?.withheld?.turns ?? null)).to.deep.equal([
        'budget?', '', 'in other words', '', 'as a table', '', 'a haiku about rain', 'Rain on the tin roof.', 'make it rhyme', 'Rain and pain.',
      ])
      expect(JSON.stringify(checked)).to.not.include('4.2M')
      // Its own answer will have been given only what passed.
      expect(checked?.given).to.deep.equal(noMemory(NONE))
    })

    it('one given more sources than can be kept goes with an earlier answer that is hidden, and only then', async () => {
      const over = { recordIds: [], readCut: true, tooMany: true, complete: false }
      rows = [
        ask(1, 'budget?'),
        answer(2, FACT, { citations: [cite('rec-1')], sourcesRead: FROM_1, sourcesGiven: NONE }),
        ask(3, 'again'),
        answer(4, `Again: ${FACT}`, { citations: [cite('rec-2')], sourcesRead: { recordIds: ['rec-2'], complete: true }, sourcesGiven: over }),
      ]
      readable = ['rec-1', 'rec-2']
      expect(await history()).to.equal(null)
      expect((await check())?.given).to.deep.include({ tooMany: true, complete: false })
      readable = ['rec-2']
      expect(contents(await history())).to.deep.equal(['budget?', '', 'again', ''])
    })

    it('one given something that could not be named is unknown, never none', async () => {
      readable = ['rec-1']
      rows = [ask(1, 'again'), answer(2, FACT, { sourcesRead: NONE, sourcesGiven: { recordIds: [], readCut: true, complete: false } })]
      expect(contents(await history())).to.deep.equal(['again', ''])
    })

    it('an old answer that names all it used says so to the turn, unless one before it is left out or it is asked again', async () => {
      readable = ['rec-1']
      const search = { type: 'tool_call', toolCallId: 'c1', toolName: 'knowledgegraph__search', args: '{"query":"budget"}', status: 'completed', resultPreview: 'other rows' }
      const older = (seq: number, recordId: string, toolName = search.toolName) =>
        [ask(seq, 'budget?'), answer(seq + 1, FACT, { runId: undefined, citations: [cite(recordId)], parts: [{ ...search, toolName }, { type: 'text', content: FACT }] })]
      rows = older(1, 'rec-1')
      expect((await check())?.given).to.deep.equal(noMemory({ recordIds: ['rec-1'], readCut: true, olderText: true, complete: true }))
      expect((await check({ leaving: rows[1]!._id }))?.given).to.not.have.property('olderText')
      // With the first one lost, the next may repeat it: neither is given.
      rows = [...older(1, 'rec-2'), ...older(3, 'rec-1')]
      expect((await check())?.given).to.deep.equal(noMemory(NONE))
      rows = [...older(1, 'rec-1', 'jira__search_issues'), ...older(3, 'rec-1')]
      expect((await check())?.given).to.include({ readCut: true }).and.not.have.property('olderText')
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
        answer(2, '3 May.', { citations: [cite('rec-2')], sourcesRead: { recordIds: ['rec-2'], complete: true, memories: false }, sourcesGiven: NONE }),
        ask(3, 'budget?'),
        answer(4, FACT, { citations: [cite('rec-1')], sourcesRead: READ_1, sourcesGiven: NONE }),
      ]
      expect(await check({ leaving: rows[3]!._id })).to.deep.equal({
        given: noMemory({ recordIds: ['rec-2'], read: ['rec-1'], mayLack: ['rec-1'], complete: true }),
        shownRuns: [],
        through: rows.at(-1)!.seq,
      })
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

  describe('which sources of an answer still being written are open to them', () => {
    const openNow = async (over: Record<string, unknown> = {}) => {
      const { open, denied } = await ownSourceCheck(() => appConfig)({ orgId: ORG, userId: DANA, recordIds: ['rec-1', 'rec-2', 'rec-3'], ...over })
      return { open: [...open], denied: [...denied] }
    }

    it('those they can open and those published to them; a check that fails says none is open and none is denied', async () => {
      readable = ['rec-1']
      published = ['rec-2']
      expect(await openNow()).to.deep.equal({ open: ['rec-1', 'rec-2'], denied: ['rec-3'] })
      accessStatus = 503
      expect(await openNow()).to.deep.equal({ open: [], denied: [] })
    })

    it('a page given by its address: open while its record is, or when no record is stored there; closed it loses the answer', async () => {
      const [mine, web] = ['https://x.example/mine', 'https://x.example/web']
      const given = { recordIds: ['rec-1'], urls: [mine, web], complete: true }
      const lost = async () => {
        const live = liveSourcesFor(appConfig, viewerOf(DANA, ORG), CHAT)
        live.watchGiven(given)
        await live.confirm()
        live.close()
        return { lost: live.lost, held: live.held }
      }
      readable = ['rec-1']
      pagesOpen = [mine]
      pagesUnknown = [web]
      expect(await lost()).to.deep.equal({ lost: false, held: false })
      expect(backend.calls.at(-1)!.body).to.deep.include({ recordIds: ['rec-1'], webUrls: [mine, web] })
      pagesOpen = []
      expect(await lost()).to.deep.equal({ lost: true, held: false })
      accessStatus = 503
      expect(await lost()).to.deep.equal({ lost: false, held: true })
    })

    describe('asked again by the clock', () => {
      const breaker = () => accessCheckBreakers.for(ORG)
      const open = () => {
        while (breaker().isClosed()) breaker().record(breaker().allow()!, 'timeout')
      }

      it('its failures never open the breaker, as those of a check of the stream itself do', async () => {
        accessStatus = 503
        for (let n = 0; n < 6; n += 1) await openNow({ again: true })
        expect(breaker().isClosed()).to.equal(true)
        for (let n = 0; n < 6; n += 1) await openNow()
        expect(breaker().isClosed()).to.equal(false)
      })

      it('while the breaker is open and lets nothing through it is not made and says nothing', async () => {
        readable = ['rec-1']
        open()
        const calls = backend.calls.length
        expect(await openNow({ again: true })).to.deep.equal({ open: [], denied: [] })
        expect(backend.calls.length).to.equal(calls)
      })

      it('one record closes the breaker again once it lets a check through', async () => {
        readable = ['rec-1', 'rec-2', 'rec-3']
        const now = Date.now()
        const clock = sinon.useFakeTimers({ now, toFake: ['Date'] })
        try {
          open()
          const calls = backend.calls.length
          expect(await openNow({ again: true })).to.deep.equal({ open: [], denied: [] })
          expect(backend.calls.length).to.equal(calls)
          clock.setSystemTime(now + 15_000)
          expect((await openNow({ again: true })).open).to.deep.equal(readable)
          expect(backend.calls.slice(calls).map((c) => (c.body as { recordIds: string[] }).recordIds)).to.deep.equal([['rec-1'], readable])
          expect(breaker().isClosed()).to.equal(true)
        } finally {
          clock.restore()
        }
      })
    })

    for (const [name, held] of [['an answer that is shown', false], ['an answer that is held', true], ['an open panel', false]] as const) {
      it(`${name}, in an organization that reads nothing else: the service is well again, and a source closed since is seen`, async () => {
        const clock = sinon.useFakeTimers({ now: Date.now(), toFake: ['Date', 'setInterval', 'clearInterval'] })
        const live =
          name === 'an open panel'
            ? new RunningSources(
                { runId: 'run-1', orgId: ORG, sessionId: CHAT, actorId: DANA, status: 'running' },
                { readJournal: async () => [], check: () => undefined },
                ownSourceCheck(() => appConfig),
              ).live
            : liveSourcesFor(appConfig, viewerOf(DANA, ORG), CHAT)
        try {
          const breaker = accessCheckBreakers.for(ORG)
          const tick = async () => {
            clock.tick(5000)
            await new Promise((resolve) => setTimeout(resolve, 60))
          }
          readable = ['rec-1', 'rec-2']
          live.watch(readable)
          if (!held) await live.confirm()
          while (breaker.isClosed()) breaker.record(breaker.allow()!, 'timeout')
          if (held) await live.confirm()
          expect(live.held).to.equal(held)
          readable = ['rec-1']
          for (let n = 0; n < 4; n += 1) await tick()
          expect(live.lost).to.equal(true)
          expect(breaker.isClosed()).to.equal(true)
        } finally {
          live.close()
          clock.restore()
        }
      })
    }

    describe('a service that can not answer', () => {
      const breaker = () => accessCheckBreakers.for(ORG)
      beforeEach(() => {
        accessStatus = 503
      })

      it('a list of thirty running requests is one failure for the organization, and hides them all', async () => {
        const runs = Array.from({ length: 30 }, (_, n) => ({
          runId: `run-${n}`, orgId: ORG, sessionId: CHAT, actorId: DANA, status: 'running', sourcesGiven: { recordIds: [`rec-${n}`], complete: true },
        })) as unknown as HarnessRun[]
        const views = new OwnRunViews({ get: async () => null }, () => ownAnswerCheck(() => appConfig), {
          readJournal: async () => [],
          check: () => ownSourceCheck(() => appConfig),
        })
        const record = sinon.spy(breaker(), 'record')
        expect((await views.hiddenAmong(runs)).size).to.equal(30)
        expect(record.callCount).to.equal(1)
        expect(breaker().isClosed()).to.equal(true)
        accessStatus = 200
        readable = runs.map((_, n) => `rec-${n}`).slice(1)
        expect([...(await views.hiddenAmong(runs))]).to.deep.equal(['run-0'])
      })

      it('one answer is one failure, however many results it gets, until a check answers again', async () => {
        const live = liveSourcesFor(appConfig, viewerOf(DANA, ORG), CHAT)
        const record = sinon.spy(breaker(), 'record')
        const result = async (id: string) => {
          live.watch([id])
          live.brought()
          await live.ready()
        }
        try {
          for (let n = 0; n < 8; n += 1) await result(`rec-${n}`)
          expect(record.callCount).to.equal(1)
          expect(breaker().isClosed()).to.equal(true)
          accessStatus = 200
          readable = Array.from({ length: 12 }, (_, n) => `rec-${n}`)
          await live.refresh([], { afresh: true })
          accessStatus = 503
          await result('rec-9')
          await result('rec-10')
          expect(record.callCount).to.equal(2)
          accessStatus = 200
          readable = ['rec-0']
          await live.refresh([], { afresh: true })
          expect(live.lost, 'a loss is seen by a check that does not count').to.equal(true)
        } finally {
          live.close()
        }
      })
    })

    it('what they brought to the chat is told from what others did, in their own org only', async () => {
      rows = [
        ask(1, 'budget?', { attachments: [{ recordId: 'rec-1' }] }),
        ask(2, 'and this?', { senderId: CAROL, attachments: [{ recordId: 'rec-2' }] }),
      ]
      const brought = async (over: Record<string, unknown> = {}) => [
        ...(await ownBroughtCheck({ orgId: ORG, userId: DANA, sessionId: rows[0]!.sessionId as string, ...over })),
      ]
      expect(await brought()).to.deep.equal(['rec-1'])
      expect(await brought({ userId: CAROL })).to.include('rec-2')
      expect(await brought({ orgId: OTHER_ORG })).to.deep.equal([])
    })

    it('is asked as that person of that org', async () => {
      readable = ['rec-1']
      await openNow({ orgId: OTHER_ORG, userId: CAROL })
      const { authorization = '' } = backend.calls.at(-1)?.headers ?? {}
      const claims = JSON.parse(Buffer.from(authorization.split('.')[1] ?? '', 'base64url').toString()) as Record<string, unknown>
      expect(claims).to.include({ orgId: OTHER_ORG, userId: CAROL })
    })
  })

  describe("whether a finished run's answer still shows", () => {
    const verdicts = (runIds: string[], over: Record<string, unknown> = {}) =>
      ownAnswerCheck(() => appConfig)({
        orgId: ORG,
        userId: DANA,
        answers: runIds.map((runId) => ({ sessionId: CHAT, runId })),
        ...over,
      })
    const shown = async (runIds: string[], over: Record<string, unknown> = {}) => [...(await verdicts(runIds, over)).shown]

    /** What every view of the run asks before it shows it: its stream, a reloaded one too, timeline, activity and steps. */
    const viewsHidden = (runId: string) =>
      new OwnRunViews({ get: async () => null }, () => ownAnswerCheck(() => appConfig)).hidden(
        { runId, orgId: ORG, sessionId: CHAT, actorId: DANA, status: 'completed' } as HarnessRun,
      )

    it('one made from a record published to them, its repeat too, while the publication holds; their next turn is told both', async () => {
      const read = { recordIds: ['rec-1'], complete: true }
      rows = [
        ask(1, 'budget?'),
        answer(2, FACT, { citations: [cite('rec-1')], sourcesRead: read, sourcesGiven: NONE, label: label(['rec-1']) }),
        ask(3, 'again'),
        answer(4, `Again: ${FACT}`, { sourcesRead: NONE, sourcesGiven: read, label: label([]) }),
      ]
      const nextTurn = () => senderHistoryCheck(() => appConfig)({ orgId: ORG, actorId: DANA, sessionId: CHAT })
      published = ['rec-1']
      expect(await shown(['run-2', 'run-4'])).to.deep.equal(['run-2', 'run-4'])
      expect([await viewsHidden('run-2'), await viewsHidden('run-4')]).to.deep.equal([false, false])
      expect((await nextTurn())?.withheld).to.equal(undefined)
      published = []
      expect(await shown(['run-2', 'run-4'])).to.deep.equal([])
      expect((await nextTurn())?.withheld?.turns.map((t) => t.content)).to.deep.equal(['budget?', '', 'again', ''])
    })

    it('only the runs whose answer the chat shows', async () => {
      readable = ['rec-2']
      rows = [
        ask(1, 'budget?'),
        answer(2, FACT, { citations: [cite('rec-1')] }),
        ask(3, 'launch date?'),
        answer(4, 'The launch is on 3 May.', { citations: [cite('rec-2')], sourcesRead: { recordIds: ['rec-2'], complete: true }, sourcesGiven: NONE }),
      ]
      expect(await shown(['run-2', 'run-4'])).to.deep.equal(['run-4'])
    })

    it('says which are hidden only because the check gave no answer', async () => {
      rows = [ask(1, 'budget?'), answer(2, FACT, { citations: [cite('rec-1')] })]
      expect([...((await verdicts(['run-2'])).unconfirmed ?? [])]).to.deep.equal([])
      accessStatus = 503
      const checked = await verdicts(['run-2'])
      expect([...checked.shown]).to.deep.equal([])
      expect([...(checked.unconfirmed ?? [])]).to.deep.equal(['run-2'])
    })

    it('not one that names no source once a record its run read is lost, nor what repeats it; both show while it is open', async () => {
      const read = { recordIds: ['rec-1'], complete: true }
      const none = { recordIds: [], complete: true }
      const picked = { appliedFilters: { kb: [{ id: 'kb-1', name: 'Plans', nodeType: 'kb', mentioned: false }] } }
      readable = ['kb-1']
      rows = [
        ask(1, 'budget?', picked),
        answer(2, FACT, { sourcesRead: read, sourcesGiven: none }),
        ask(3, 'again'),
        answer(4, `Again: ${FACT}`, { sourcesRead: none, sourcesGiven: read }),
        ask(5, 'hello'),
        answer(6, 'Hello Dana.', { sourcesRead: none, sourcesGiven: none }),
      ]
      expect(await shown(['run-2', 'run-4', 'run-6'])).to.deep.equal(['run-6'])
      expect([await viewsHidden('run-2'), await viewsHidden('run-4'), await viewsHidden('run-6')]).to.deep.equal([true, true, false])
      readable = ['rec-1', 'kb-1']
      expect(await shown(['run-2', 'run-4', 'run-6'])).to.have.length(3)
    })

    it('not a service agent’s once the agent can no longer open what the run read; its views follow', async () => {
      rows = [ask(1, 'budget?'), answer(2, FACT, { sourcesRead: { recordIds: ['rec-agent'], complete: true, asAgent: true }, sourcesGiven: NONE })]
      const ofAgent = { answers: [{ sessionId: CHAT, runId: 'run-2', agentKey: 'agent-1' }] }
      expect(await shown(['run-2'], ofAgent)).to.deep.equal(['run-2'])
      agentOpens = []
      expect(await shown(['run-2'], ofAgent)).to.deep.equal([])
      const run = { runId: 'run-2', orgId: ORG, sessionId: CHAT, actorId: DANA, agentKey: 'agent-1', status: 'completed' } as HarnessRun
      expect(await new OwnRunViews({ get: async () => null }, () => ownAnswerCheck(() => appConfig)).hidden(run)).to.equal(true)
    })

    it("the owner's answer to an earlier owner's question goes by what its own run read, as in the chat", async () => {
      chat = { handedOver: [{ from: CAROL, seq: 1 }] }
      readable = ['rec-2']
      const again = (recordId: string) => [
        ask(1, 'budget?', { appliedFilters: { apps: [], kb: [{ id: 'kb-closed', name: 'Plans' }] } }),
        answer(2, 'Room Birch.', { requestedBy: DANA, inReplyTo: String(1).padStart(24, '0'), sourcesRead: { recordIds: [recordId], complete: true }, sourcesGiven: NONE }),
      ]
      rows = again('rec-2')
      expect(await shown(['run-2'])).to.deep.equal(['run-2'])
      rows = again('rec-1')
      expect(await shown(['run-2'])).to.deep.equal([])
    })

    it('not a run with no answer in the chat, one removed from it, or one of another org', async () => {
      rows = [ask(1, 'hello'), answer(2, 'Hello Dana.'), answer(4, 'Gone.', { removedAt: new Date(5) })]
      expect(await shown(['run-2', 'run-4', 'run-9'])).to.deep.equal(['run-2'])
      expect(await shown(['run-2'], { orgId: OTHER_ORG })).to.deep.equal([])
      expect([...(await verdicts(['run-2', 'run-4', 'run-9'])).absent]).to.deep.equal(['run-4', 'run-9'])
    })

    it('a deleted source hides it as a lost one does, before its text is removed and after', async () => {
      rows = [ask(1, 'budget?'), answer(2, FACT, { citations: [cite('rec-1')] })]
      expect(await shown(['run-2'])).to.deep.equal([])
      removed = ['rec-1']
      rows = [ask(1, 'budget?'), answer(2, '', { sourceRemoved: true, sourcesRead: { recordIds: ['rec-1'], complete: true } })]
      const after = await verdicts(['run-2'])
      expect([[...after.shown], [...after.absent]]).to.deep.equal([[], []])
      expect(await viewsHidden('run-2')).to.equal(true)
    })

    it('a source in the trash hides it, and what was made from it, as a lost one does; restored, both show', async () => {
      const given = { recordIds: ['rec-1'], complete: true }
      const none = { recordIds: [], complete: true }
      rows = [
        ask(1, 'budget?'),
        answer(2, FACT, { citations: [cite('rec-1')], sourcesRead: given, sourcesGiven: none }),
        ask(3, 'again'),
        answer(4, `Again: ${FACT}`, { sourcesRead: none, sourcesGiven: given }),
      ]
      trashed = ['rec-1']
      expect(await shown(['run-2', 'run-4'])).to.deep.equal([])
      expect([await viewsHidden('run-2'), await viewsHidden('run-4')]).to.deep.equal([true, true])
      trashed = []
      readable = ['rec-1']
      expect(await shown(['run-2', 'run-4'])).to.deep.equal(['run-2', 'run-4'])
      expect([await viewsHidden('run-2'), await viewsHidden('run-4')]).to.deep.equal([false, false])
    })

    it('an answer made from an earlier one follows it, however many answers lie between', async () => {
      const given = { recordIds: ['rec-1'], complete: true }
      const none = { recordIds: [], complete: true }
      rows = [
        ask(1, 'budget?'),
        answer(2, FACT, { citations: [cite('rec-1')], sourcesRead: given, sourcesGiven: none }),
        ask(3, 'again'),
        answer(4, `Again: ${FACT}`, { sourcesRead: none, sourcesGiven: given }),
        ask(5, 'and again'),
        answer(6, `Once more: ${FACT}`, { sourcesRead: none, sourcesGiven: given }),
        ask(7, 'hello'),
        answer(8, 'Hello Dana.', { sourcesRead: none, sourcesGiven: none }),
      ]
      expect(await shown(['run-2', 'run-4', 'run-6', 'run-8'])).to.deep.equal(['run-8'])
      readable = ['rec-1']
      expect(await shown(['run-2', 'run-4', 'run-6', 'run-8'])).to.have.length(4)
    })

    it('an answer from before that was kept: hidden once one before it is, and only then', async () => {
      rows = [
        ask(1, 'hello'),
        answer(2, 'Hello Dana.'),
        ask(3, 'budget?'),
        answer(4, FACT, { citations: [cite('rec-1')] }),
        ask(5, 'again'),
        answer(6, `Again: ${FACT}`),
      ]
      expect(await shown(['run-2', 'run-4', 'run-6'])).to.deep.equal(['run-2'])
      readable = ['rec-1']
      expect(await shown(['run-2', 'run-4', 'run-6'])).to.have.length(3)
    })

    it('none that a failed check could not confirm', async () => {
      accessStatus = 500
      readable = ['rec-1']
      rows = [ask(1, 'budget?'), answer(2, FACT, { citations: [cite('rec-1')] })]
      expect(await shown(['run-2'])).to.deep.equal([])
    })

    it('the chats of one list share one time limit: past it no other chat is checked, and its answer does not show', async () => {
      const CHAT_2 = 'bbbbbbbbbbbbbbbbbbbbbbbc'
      readable = ['rec-1', 'rec-2']
      rows = [
        answer(2, FACT, { citations: [cite('rec-1')] }),
        answer(4, 'The launch is on 3 May.', { citations: [cite('rec-2')], sessionId: CHAT_2 }),
      ]
      setConversationRepository({
        findHarnessSession: async () => ({ session: { userId: DANA }, sessionType: 'chat', nextSeq: 99 }),
        listMessages: async (id: string, q: { maxSeq?: number }) =>
          rows.filter((r) => r.sessionId === id && r.seq <= (q.maxSeq ?? Infinity)).map((dto) => ({ dto: structuredClone(dto) })),
        listMessagesOfRuns: async (_orgId: string, _sessions: string[], runIds: string[]) => rows.filter((r) => runIds.includes(String(r.runId))),
        listLabelledAnswers: answersWithoutLabels,
        listRedactedRecordIds: async () => [],
      } as never)
      const answers = [
        { sessionId: CHAT, runId: 'run-2' },
        { sessionId: CHAT_2, runId: 'run-4' },
      ]
      const checked: string[] = []
      onCheck = (ids) => void checked.push(...ids)
      expect(await shown([], { answers })).to.deep.equal(['run-2', 'run-4'])
      expect(checked).to.deep.equal(['rec-1', 'rec-2'])

      checked.length = 0
      const clock = sinon.useFakeTimers({ now: Date.now(), toFake: ['Date'] })
      onCheck = (ids) => {
        checked.push(...ids)
        // The first check takes all the time there is.
        clock.tick(5_000)
      }
      expect(await shown([], { answers })).to.not.include('run-4')
      expect(checked).to.deep.equal(['rec-1'])
    })
  })

  /** The routes that read a finished run, each over the check above, with a journal that still holds all the run read and wrote. */
  describe('every route of a finished run whose source was deleted', () => {
    const journal = withCitations(readJournal('agent_quick_tool_call'), [recordCitation('rec-1', 1)])
    const ANSWER = 'You get 25 days of paid leave a year.'
    /** The answer's words, a file its search named, and what the file it cites is called and says. */
    const LEAKS = ['25 days', 'Leave policy', 'NAME-rec-1', 'SNIPPET-rec-1']
    const events = journal.events.map((e) => ({ ...e, orgId: ORG, sessionId: CHAT, streamId: CHAT }))
    const run = {
      runId: journal.runId,
      orgId: ORG,
      sessionId: CHAT,
      actorId: DANA,
      status: 'completed',
      harnessMajor: 2,
      input: { query: journal.query },
      followups: [{ text: 'Can the 25 days in Leave policy be carried over?' }],
      createdAt: 1_000,
      updatedAt: 2_000,
    } as unknown as HarnessRun
    const scope = { orgId: ORG, actorId: DANA, sessionId: CHAT }

    const deps = () => ({
      runs: { streamAccess: async () => ({ run, access: { audience: 'owner' } }) },
      executions: { get: async () => run },
      journal: {
        readRun: async (_org: string, runId: string, after: number, limit: number) =>
          events.filter((e) => e.runId === runId && e.seq > after).slice(0, limit),
      },
      journals: new JournalService(new InMemoryPayloadStore(), testCipher()),
      tail: new InMemoryJournalTail(),
      // The credential's own record check stays open: what is kept back is kept back by the answer's verdict.
      citations: new SharedCitationService(new InMemoryRecordReadAccess().grant('Bearer dana', 'rec-1')),
      ownRuns: new OwnRunViews({ get: async () => null }, () => ownAnswerCheck(() => appConfig)),
    })
    const written = async (open: (sink: FrameSink) => { done: Promise<void> }): Promise<string> => {
      let body = ''
      await open({ write: (chunk) => ((body += chunk), true), end: () => undefined, onDrain: () => undefined, pending: 0 }).done
      return body
    }
    const conversationView: RunConversationView = (viewer, conversation, opts) =>
      redactRunConversationFor(appConfig, viewer, conversation, opts)
    const stream = (lastEventId?: string) => {
      const { citations, ...rest } = deps()
      const service = new RunStreamService({
        ...rest,
        conversations: {
          finishedConversation: async () => ({
            _id: CHAT,
            initiator: DANA,
            messages: rows.map((row) => structuredClone(Object.fromEntries(Object.entries(row).filter(([key]) => key !== '_id')))),
          }),
        },
        conversationView,
        liveBus: null,
        sharedCitations: citations,
        sharedArtifacts: new SharedArtifactService(new InMemoryArtifactReadAccess()),
      } as never)
      return written((sink) =>
        service.open({ run, audience: 'owner', authorization: 'Bearer dana', ...(lastEventId !== undefined && { lastEventId }) }, sink),
      )
    }
    /** Where a client that read the run's first frames asks to go on from. */
    let cursor: string

    const ROUTES: Array<[name: string, read: () => Promise<string>]> = [
      ['the stream, replayed', () => stream()],
      ['the stream, reconnected', () => stream(cursor)],
      [
        'the timeline',
        async () =>
          JSON.stringify(await new RunTimelineService({ ...deps(), workspaces: null, ledger: null } as never).timeline(scope, run.runId, 'Bearer dana')),
      ],
      [
        'the activity',
        () => written((sink) => new RunActivityService({ ...deps(), bus: null } as never).stream(run, sink, undefined, 'Bearer dana')),
      ],
      [
        'the suggested questions',
        async () => JSON.stringify(await new RunFollowupsService({ ...deps(), bus: null } as never).read(scope, run.runId, 0)),
      ],
    ]

    const answered = (content: string, over: Record<string, unknown>) =>
      answer(2, content, { runId: run.runId, sourcesRead: FROM_1, sourcesGiven: NONE, ...over })

    beforeEach(async () => {
      // These rows are the whole chat: its store holds nothing before them.
      configureVisibility({ rowsUpTo: async () => [] })
      readable = ['rec-1']
      rows = [ask(1, journal.query), answered(ANSWER, { citations: [{ citationId: 'c-1', citationData: recordCitation('rec-1', 1) }] })]
      cursor = parseSse(await stream()).filter((e) => e.id !== undefined)[1]!.id!
    })
    afterEach(() => resetVisibility())

    for (const [name, read] of ROUTES) {
      it(`${name}: nothing of it while the source is in the trash, all of it once restored, nothing once it is gone`, async () => {
        const nothing = async (when: string) => {
          const body = await read()
          for (const leak of LEAKS) expect(body, `${when}: ${leak}`).to.not.include(leak)
        }
        expect(await read(), 'open').to.include('25 days')

        readable = []
        trashed = ['rec-1']
        await nothing('in the trash')

        readable = ['rec-1']
        trashed = []
        expect(await read(), 'restored').to.include('25 days')

        // Gone for good: the chat's row is emptied, the run's journal is not.
        readable = []
        trashed = ['rec-1']
        await nothing('deleted, its row not emptied yet')
        removed = ['rec-1']
        rows = [ask(1, journal.query), answered('', { sourceRemoved: true })]
        await nothing('deleted')
      })
    }
  })
})
