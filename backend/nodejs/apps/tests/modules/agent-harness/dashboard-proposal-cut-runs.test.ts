/**
 * A harness run that suggested a dashboard, cut after every event it wrote and then answered, failed, cancelled or left open.
 * Its row is built as Node builds it, judged for another person by the function the page and the live stream use, and
 * streamed to them from every frame they could come back after.
 */
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { AIServiceCommand } from '../../../src/libs/commands/ai_service/ai.service.command'
import { asAccount } from '../../../src/libs/context/orgContext'
import { registerUpstreams } from '../../../src/libs/http/upstream-call'
import { setConversationRepository } from '../../../src/libs/repositories/conversation'
import { holdsDashboard } from '../../../src/modules/agent-harness/domain/dashboard-proposals'
import type { JournalEvent } from '../../../src/modules/agent-harness/domain/journal'
import { ArtifactAccess } from '../../../src/modules/agent-harness/projection/artifact-access'
import type { AnswerAccess } from '../../../src/modules/agent-harness/projection/audiences'
import { CitationAccess } from '../../../src/modules/agent-harness/projection/citation-access'
import { RunProjector } from '../../../src/modules/agent-harness/projection/run-projector'
import { parseStreamId } from '../../../src/modules/agent-harness/projection/stream-id'
import { runTranscript } from '../../../src/modules/agent-harness/projection/transcript'
import { configureVisibility, resetVisibility } from '../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { conversationForViewer } from '../../../src/modules/enterprise_search/utils/utils'
import { registerAppUpstreams } from '../../../src/modules/tokens_manager/config/config'
import { modelResponse } from './support/model-response'

/** What tells something of the dashboard, and what the model only said on its way there. */
const TOLD = ['Quokkatitle', 'Quokkafilter', 'Quokkaperson', '73219', 'dpr_quokka', 'u-quokka-9', 'dashboard_propos']
const ALONG = ['Quokkareason', 'Quokkanarration']
const inside = (value: unknown, words = [...TOLD, ...ALONG]): string[] => {
  const text = JSON.stringify(value ?? null)
  return words.filter((word) => text.includes(word))
}
const DEFINITION = {
  schemaVersion: 1, title: 'Quokkatitle',
  queries: { provenance: { where: [{ field: 'labels', in: ['Quokkafilter'] }, { person: { role: 'assignee', ids: ['u-quokka-9'] } }] } },
  tiles: [{ type: 'number', title: 'Quokkatitle', width: 'third', query: 'provenance' }],
}
const TEXT = 'I suggested Quokkatitle: 73219 with Quokkafilter for Quokkaperson.'
const RUN = 'run-q'

type Spec = [type: string, data: Record<string, unknown>, writer?: 'node' | 'worker']
const inline = (text: string) => ({ ref: `inline:${Buffer.from(text).toString('base64url')}`, hash: `sha256:${'0'.repeat(64)}`, size: Buffer.byteLength(text) })
const journal = (specs: Spec[]): JournalEvent[] => specs.map(([type, data, writer = 'worker'], n) => ({
  orgId: 'org-1', sessionId: 'ses-1', streamId: 'ses-1', seq: n + 1, runId: RUN, attemptId: 'a-1', fence: 1, type, schemaVersion: 1, critical: !type.startsWith('x.'),
  ts: `2026-12-27T12:00:${String(n).padStart(2, '0')}.000Z`, writer, visibility: 'owner', data,
}) as JournalEvent)
/** `wrapped`: reached through `call_tool`, as a tool the model found while the chat ran. */
const turn = (n: number, name: string, wrapped = false): Spec[] => {
  const args = JSON.stringify({ definition: DEFINITION })
  const made = { id: `c${n}`, name, args: { definition: DEFINITION } }
  const said = JSON.stringify({ proposalId: 'dpr_quokka', tiles: [{ value: 73219, counts: 'assignee is “Quokkaperson”' }] })
  return [
    ['turn.started', { turn: n }], ['model.request', { modelAttempt: 1 }],
    ['model.response', modelResponse('Quokkanarration', [wrapped ? { ...made, name: 'call_tool', args: { name, arguments: made.args } } : made])],
    ['x.pipeshub.message.presented', { text: 'Quokkanarration', reasoning: 'Quokkareason' }],
    ['x.pipeshub.tool.call_presented', { callId: `c${n}`, toolName: name, argsJson: args, argsSummary: 'Quokkatitle' }],
    ['tool.intent', { invocationId: `t${n}.0`, toolId: `pipeshub@dashboards/${name.split('__')[1]}`, effect: 'read' }],
    ['tool.outcome', { invocationId: `t${n}.0`, status: 'ok', resultRef: inline(JSON.stringify({ content: said, isError: false })) }],
    ['x.pipeshub.tool.result_presented', { callId: `c${n}`, status: 'completed', content: said, resultSummary: 'Quokkaperson' }],
  ]
}
const suggesting = (wrapped: boolean): Spec[] => [
  ['run.admitted', { runKind: 'interactive', principalRef: 'p_user' }, 'node'], ['run.claimed', { attempt: 1, fence: 1, leaseMs: 60_000 }, 'node'],
  ['x.pipeshub.goal.presented', { description: 'q' }],
  ...turn(1, 'dashboards__preview', wrapped), ...turn(2, 'dashboards__propose', wrapped), ['x.pipeshub.dashboard.proposed', { proposalId: 'dpr_quokka', definition: DEFINITION }],
  ['turn.started', { turn: 3 }], ['model.request', { modelAttempt: 1 }], ['model.response', modelResponse(TEXT)], ['x.pipeshub.message.presented', { text: TEXT }],
]
const WHOLE = suggesting(false)
const WRAPPED = suggesting(true)
/** The same after a record query, whose figures' records are all named: alone, such an answer shows to who can open them. */
const QUERIED = 8
const AFTER_A_QUERY: Spec[] = [
  ...WHOLE.slice(0, 3),
  ...(JSON.parse(JSON.stringify(turn(0, 'knowledgegraph__find_records')).replace(/Quokka(narration|reason|title|filter|person)|73219|dpr_quokka|u-quokka-9/g, 'x')) as Spec[]),
  ...WHOLE.slice(3),
]
const ENDS: Record<string, Spec[]> = {
  answered: [
    ['x.pipeshub.answer.finalized', { outcome: 'answered', answer: TEXT, partTexts: ['Quokkanarration', 'Quokkanarration', TEXT], citations: [], confidence: 'High' }],
    ['run.completed', { outcome: 'answered' }, 'node'],
  ],
  failed: [['run.failed', { errorType: 'worker_lost', message: 'Quokkareason' }, 'node']],
  cancelled: [['run.cancelled', { reason: 'user' }, 'node']],
  'still open': [],
}

/** The first event to cut after: an answer can tell of a dashboard from the response that first calls for one. */
const firstCut = (end: string): number => (end === 'answered' ? WHOLE.findIndex(([type]) => type === 'model.response') + 1 : 3)

interface Saved { kind: string; message?: string; parts?: unknown[]; completion?: { answer?: string; parts?: unknown[] } }
const saved = (events: JournalEvent[]): Saved | null => runTranscript(events, RUN) as unknown as Saved | null
const partsOf = (row: Saved | null): unknown[] => (row?.kind === 'answer' ? row.completion?.parts : row?.parts) ?? []

const [ORG, ASKER, OTHER] = ['a'.repeat(24), 'd'.repeat(24), 'c'.repeat(24)]
/** As this build keeps them, none at all, and lists that say they name everything. */
const LISTS: Array<Record<string, unknown>> = [
  { sourcesRead: { recordIds: [''], complete: false } }, {},
  {
    sourcesRead: { recordIds: ['r1'], complete: true, callsCounted: true, memories: false, allNamed: true },
    sourcesGiven: { recordIds: [], complete: true, callsCounted: true, memories: false },
  },
]

const TALLIED = {
  sourcesRead: { recordIds: ['r1'], complete: true, callsCounted: true, memories: false, tallied: ['r1'] },
  sourcesGiven: { recordIds: [], complete: true, callsCounted: true, memories: false },
}

describe('a run that suggested a dashboard, cut anywhere', function () {
  this.timeout(60_000)
  beforeEach(() => {
    registerAppUpstreams({ aiBackend: 'http://ai.test', jwtSecret: 'j', scopedJwtSecret: 's', iamBackend: 'http://iam.test' } as never)
    configureVisibility({
      labelRule: async () => false,
      readable: async (_who: never, ids: Iterable<string>) => ({ readable: new Set(ids), asked: new Set(ids), deleted: new Set<string>(), failed: false, validUntil: Date.now() + 30_000 }),
    } as never)
    sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async () =>
      ({ statusCode: 200, data: { accessible: ['r1'], accessibleUrls: [], unmatchedUrls: [], deleted: [] }, msg: '' }) as never)
    // The store gives a row for each answer it still has; one it has no row of is unconfirmed, and hides whatever it holds.
    setConversationRepository({
      listRedactedRecordIds: async () => [], listMessageLabels: async () => new Map(), listMessages: async () => [], listLabelledAnswers: async () => [{ seq: 2 }],
    } as never)
  })
  afterEach(() => {
    registerUpstreams({})
    resetVisibility()
    setConversationRepository(undefined)
    sinon.restore()
  })

  it('a row that tells anything of it holds the step or the part that keeps it with its asker', () => {
    let telling = 0
    for (const [end, tail] of Object.entries(ENDS)) {
      if (tail.length === 0) continue
      for (const run of [WHOLE, WRAPPED]) for (let cut = firstCut(end); cut <= run.length; cut += 1) {
        const row = saved(journal([...run.slice(0, cut), ...tail]))
        const told = inside(row, TOLD)
        telling += Number(told.length > 0)
        if (told.length > 0) expect(holdsDashboard(partsOf(row)), `${end} after event ${cut}${run === WRAPPED ? ', wrapped' : ''}: ${told.join(', ')}`).to.equal(true)
      }
    }
    expect(telling, 'rows that tell something').to.be.greaterThan(40)
  })

  /** What another person is given of `events`: the page, and live after each frame they could come back after. */
  const givenToAnother = async (events: JournalEvent[], ended: boolean, lists: Record<string, unknown>) => {
    const row = saved(events)
    const chat = 'e'.repeat(24)
    const question = { _id: 'f'.repeat(24), sessionId: chat, seq: 1, messageType: 'user_query', content: 'q', requestedBy: ASKER, authorUserId: ASKER }
    const rows = ended ? [question, {
      _id: 'b'.repeat(24), sessionId: chat, seq: 2, runId: RUN, messageType: row?.kind === 'answer' ? 'bot_response' : 'error', requestedBy: ASKER,
      content: row?.completion?.answer ?? row?.message ?? '', parts: partsOf(row), citations: [], ...lists,
    }] : []
    const page = await asAccount(ORG, OTHER, 'test', () => conversationForViewer(
      { aiBackend: 'http://ai.test', jwtSecret: 'j', scopedJwtSecret: 's' } as never, { userId: OTHER, orgId: ORG },
      { _id: chat, userId: ASKER, initiator: ASKER, messages: rows } as never)) as { messages: Array<Record<string, unknown>> }
    const shown = page.messages[1]
    // As the stream decides it from the same view.
    const answer: AnswerAccess = !ended ? 'undecided'
      : shown === undefined || shown.answerHidden !== undefined ? 'withheld' : shown.reasonWithheld === true ? 'failed' : 'shown'
    const frames = (audience: 'shared' | 'owner', after: string | null) => {
      const projector = new RunProjector({
        runId: RUN, sessionId: 'ses-1', conversationId: 'conv-1', goal: 'q', audience,
        citations: () => CitationAccess.denyRecords(), artifacts: () => ArtifactAccess.hideAll(), answer: () => answer,
      }, after === null ? null : parseStreamId(after)!.position)
      return [...projector.begin(), ...projector.project(events), ...(ended ? projector.finish({ messages: audience === 'owner' ? rows : page.messages }, {}) : [])]
    }
    return { page, live: [null, ...frames('owner', null).map(({ id }) => id)].map((after) => ({ after, frames: frames('shared', after).map(({ frame }) => frame) })) }
  }

  for (const [end, tail] of Object.entries(ENDS)) {
    it(`${end}: another person is given no word of it, on the page or live, whenever they come back`, async () => {
      for (const [run, from, kept] of [[WHOLE, 0, LISTS], [WRAPPED, 0, LISTS], [AFTER_A_QUERY, QUERIED, [TALLIED]]] as const) for (let cut = from + firstCut(end); cut <= run.length; cut += 1) {
        for (const lists of kept) {
          const { page, live } = await givenToAnother(journal([...run.slice(0, cut), ...tail]), tail.length > 0, lists)
          const where = `cut after ${cut} (${run[cut - 1]![0]}${run === WRAPPED ? ', wrapped' : ''}), ${JSON.stringify(lists).slice(0, 60)}`
          expect(inside(page), `the page, ${where}`).to.deep.equal([])
          for (const { after, frames } of live) expect(inside(frames), `live after ${String(after)}, ${where}`).to.deep.equal([])
        }
      }
    })
  }

  for (const [other, lists] of [['search', LISTS[2]!], ['find_records', TALLIED]] as const) it(`the same run with another tool, whose lists name everything, is seen by these means (${other})`, async () => {
    const search = (specs: Spec[]) => JSON.parse(JSON.stringify(specs.filter(([type]) => type !== 'x.pipeshub.dashboard.proposed')).replace(/dashboards__\w+/g, `knowledgegraph__${other}`)) as Spec[]
    const { page, live } = await givenToAnother(journal([...search(WHOLE), ...ENDS.answered!]), true, lists)
    expect(inside(page)).to.include('Quokkatitle')
    expect(inside(live[0]!.frames)).to.include('Quokkatitle')
  })
})
