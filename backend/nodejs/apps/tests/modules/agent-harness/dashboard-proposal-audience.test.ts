/**
 * A dashboard a run suggests is its asker's alone. Whoever else follows the run, or reads what it left, is given nothing
 * of it: not live, not on a reconnect, not in the finished answer, and not in the call that made it.
 */
import { expect } from 'chai';
import { journalRecordIds, redactEventData } from '../../../src/modules/agent-harness/domain/journal-record-redaction';
import { holdsDashboard } from '../../../src/modules/agent-harness/domain/dashboard-proposals';
import type { JournalEvent } from '../../../src/modules/agent-harness/domain/journal';
import { NODE_CAPABILITIES } from '../../../src/modules/agent-harness/domain/node-capabilities';
import { ArtifactAccess } from '../../../src/modules/agent-harness/projection/artifact-access';
import { CitationAccess } from '../../../src/modules/agent-harness/projection/citation-access';
import type { AguiFrame, Audience } from '../../../src/modules/agent-harness/projection/frames';
import { RunProjector } from '../../../src/modules/agent-harness/projection/run-projector';
import { foldTimeline } from '../../../src/modules/agent-harness/projection/timeline';
import { parseStreamId } from '../../../src/modules/agent-harness/projection/stream-id';
import { runTranscript } from '../../../src/modules/agent-harness/projection/transcript';
import { modelResponse } from './support/model-response';

const RUN = 'run-1';
const TITLE = 'Zanzibar title';
const VALUE = 'Zanzibar label';
const PERSON = 'Zanzibar Quill';
const DEFINITION = {
  schemaVersion: 1,
  title: TITLE,
  queries: { q: { where: [{ field: 'labels', in: [VALUE] }, { person: { role: 'assignee', ids: ['u-priya-5'] } }] } },
  tiles: [{ type: 'number', title: TITLE, width: 'third', query: 'q' }],
};
const PROPOSAL = { proposalId: 'dpr_1', definition: DEFINITION };
/** Every word of the definition or of what the call answered that nobody else may read. */
const PRIVATE = [TITLE, VALUE, PERSON, 'u-priya-5', 'dpr_1', 'dashboard_proposed', 'dashboard_proposal'];

type Spec = [type: string, data: Record<string, unknown>, writer?: 'node' | 'worker'];
const inline = (text: string) => ({
  ref: `inline:${Buffer.from(text).toString('base64url')}`,
  hash: `sha256:${'0'.repeat(64)}`,
  size: Buffer.byteLength(text),
});
const journal = (specs: Spec[]): JournalEvent[] =>
  specs.map(
    ([type, data, writer = 'worker'], index) =>
      ({
        orgId: 'org-1', sessionId: 'ses-1', streamId: 'ses-1', seq: index + 1, runId: RUN, attemptId: 'a-1', fence: 1, type,
        schemaVersion: 1, critical: !type.startsWith('x.'), ts: `2026-12-27T12:00:${String(index).padStart(2, '0')}.000Z`, writer,
        visibility: 'owner', data,
      }) as JournalEvent,
  );

const call = (turn: number, name: string): Spec[] => {
  const callId = `c${turn}`;
  const args = JSON.stringify({ definition: DEFINITION });
  const said = JSON.stringify({ proposalId: 'dpr_1', tiles: [{ value: 7, counts: `assignee is “${PERSON}”` }] });
  return [
    ['turn.started', { turn }],
    ['model.request', { modelAttempt: 1 }],
    ['model.response', modelResponse('', [{ id: callId, name, args: { definition: DEFINITION } }])],
    ['x.pipeshub.message.presented', { text: '' }],
    ['x.pipeshub.tool.call_presented', { callId, toolName: name, argsJson: args, argsSummary: 'Suggested a dashboard' }],
    ['tool.intent', { invocationId: `t${turn}.0`, toolId: 'pipeshub@dashboards/propose', effect: 'read' }],
    ['tool.outcome', { invocationId: `t${turn}.0`, status: 'ok', resultRef: inline(JSON.stringify({ content: said, isError: false })) }],
    ['x.pipeshub.tool.result_presented', { callId, status: 'completed', content: said }],
    ['x.pipeshub.citations.recorded', { callId, knownRecordIds: ['r1'] }],
  ];
};
const MADE: Spec[] = [
  ['run.admitted', { runKind: 'interactive', principalRef: 'p_user' }, 'node'],
  ['run.claimed', { attempt: 1, fence: 1, leaseMs: 60000 }, 'node'],
  ['x.pipeshub.goal.presented', { description: 'q' }],
  ...call(1, 'dashboards__preview'),
  ...call(2, 'dashboards__propose'),
  ['x.pipeshub.dashboard.proposed', PROPOSAL],
];
const ANSWERED: Spec[] = [
  ...MADE,
  ['turn.started', { turn: 3 }],
  ['model.request', { modelAttempt: 1 }],
  ['model.response', modelResponse('Here it is.')],
  ['x.pipeshub.message.presented', { text: 'Here it is.' }],
  ['x.pipeshub.answer.finalized', { outcome: 'answered', answer: 'Here it is.', partTexts: ['', '', 'Here it is.'], citations: [], confidence: 'High' }],
  ['run.completed', { outcome: 'answered' }, 'node'],
];
const FAILED: Spec[] = [...MADE, ['run.failed', { errorType: 'worker_lost' }, 'node']];

/**
 * Everything the stream sends, with Node's own last frame, which carries the saved row; for a client that comes back, what
 * comes after the frame it has.
 */
const sent = (specs: Spec[], audience: Audience, has: string | null = null) => {
  const projector = new RunProjector({
    runId: RUN, sessionId: 'ses-1', conversationId: 'conv-1', goal: 'q', audience,
    // A reader who may see all of the answer.
    citations: () => CitationAccess.denyRecords(),
    artifacts: () => ArtifactAccess.hideAll(),
    answer: () => 'shown',
  }, has === null ? null : parseStreamId(has)!.position);
  const events = journal(specs);
  const saved = runTranscript(events, RUN);
  const begun = [...projector.begin(), ...projector.project(events)];
  if (saved === null) return begun;
  const parts = saved.kind === 'answer' ? saved.completion['parts'] : saved.parts;
  return [
    ...begun,
    ...projector.finish({ messages: [{ messageType: 'bot_response', content: 'Here it is.', parts }] }, {}),
  ];
};
const stream = (specs: Spec[], audience: Audience): AguiFrame[] => sent(specs, audience).map(({ frame }) => frame);
const holds = (value: unknown): string[] => PRIVATE.filter((word) => JSON.stringify(value).includes(word));
const proposed = (frames: AguiFrame[]): AguiFrame[] =>
  frames.filter((frame) => frame.type === 'CUSTOM' && frame['name'] === 'dashboard_proposed');

describe('who sees a dashboard a run suggests', () => {
  it('its asker is shown it live, in a frame of its own', () => {
    expect(proposed(stream(ANSWERED, 'owner'))).to.deep.equal([
      { type: 'CUSTOM', name: 'dashboard_proposed', value: PROPOSAL, runId: RUN },
    ]);
  });

  for (const audience of ['shared', 'external', 'slack'] as const) {
    it(`${audience}: gets the answer and not a word of it, however the run ends`, () => {
      for (const specs of [ANSWERED, FAILED, [...MADE, ['run.cancelled', { reason: 'user' }, 'node']] as Spec[]]) {
        const frames = stream(specs, audience);
        expect(frames.length).to.be.greaterThan(1);
        expect(holds(frames)).to.deep.equal([]);
      }
      expect(JSON.stringify(stream(ANSWERED, audience))).to.include('Here it is.');
    });
  }

  it('from the moment the model asked for it: its asker sees which call it is, nobody else what was asked', () => {
    for (const name of ['dashboards__preview', 'dashboards__propose']) {
      const asked: Spec[] = [...MADE.slice(0, 3), ...call(1, name).slice(0, 3)];
      expect(asked.at(-1)![0]).to.equal('model.response');
      const timeline = foldTimeline(journal(asked), RUN);
      expect(timeline.turns.flatMap((turn) => turn.calls).map((made) => [made.name, JSON.parse(made.argsJson)]))
        .to.deep.equal([[name, { definition: DEFINITION }]]);
      expect(holds(stream(asked, 'owner'))).to.include.members([TITLE, VALUE, 'u-priya-5']);
      for (const end of [[], FAILED.slice(-1)])
        for (const audience of ['shared', 'external', 'slack'] as const)
          expect(holds(stream([...asked, ...end], audience)), `${name}, ${audience}, ${end.length}`).to.deep.equal([]);
    }
  });

  it('a client that comes back after any frame: its asker has it once, nobody else ever', () => {
    for (const specs of [ANSWERED, FAILED]) {
      const whole = sent(specs, 'owner');
      whole.forEach(({ id }, at) => {
        const both = [...whole.slice(0, at + 1), ...sent(specs, 'owner', id)].map(({ frame }) => frame);
        expect(proposed(both), `after frame ${id}`).to.have.length(1);
      });
      for (const audience of ['shared', 'external', 'slack'] as const)
        for (const { id } of [...sent(specs, audience), ...whole])
          expect(holds(sent(specs, audience, id)), `${audience}, after ${id}`).to.deep.equal([]);
    }
  });

  it('one who may see the answer is told that steps were left out, nothing more', () => {
    const final = stream(ANSWERED, 'shared').find((frame) => frame.type === 'STATE_SNAPSHOT')!;
    const { parts, activityWithheld } = final['snapshot'] as Record<string, unknown>;
    expect(parts).to.have.length(1);
    expect(activityWithheld).to.equal(true);
  });
});

describe('what is kept of a dashboard a run suggests', () => {
  const saved = (specs: Spec[]) => runTranscript(journal(specs), RUN)!;
  const PART = { type: 'dashboard_proposal', ...PROPOSAL, runId: RUN };

  it('a part of the answer, neither text nor a job card, and no field of it', () => {
    const { kind, ...row } = saved(ANSWERED);
    expect(kind).to.equal('answer');
    const { completion } = row as { completion: Record<string, unknown> };
    const { parts, ...fields } = completion as { parts: Array<Record<string, unknown>> };
    expect(parts.filter((part) => part['type'] === 'dashboard_proposal')).to.deep.equal([PART]);
    expect(holds(fields)).to.deep.equal([]);
    expect(holds(parts.filter((part) => !['tool_call', 'dashboard_proposal'].includes(String(part['type']))))).to.deep.equal([]);
  });

  it('it stays with a run that failed or was stopped: the person saw the card', () => {
    const failed = saved(FAILED) as { parts?: unknown[] };
    expect(failed.parts).to.deep.include(PART);
    const stopped = saved([...MADE, ['run.cancelled', { reason: 'user' }, 'node']]) as unknown as { completion: { parts: unknown[] } };
    expect(stopped.completion.parts).to.deep.include(PART);
  });

  it('a change of a dashboard names it and its version', () => {
    const change = { ...PROPOSAL, dashboardId: 'd-1', baseVersion: 3 };
    const timeline = foldTimeline(journal([...MADE.slice(0, -1), ['x.pipeshub.dashboard.proposed', change]]), RUN);
    expect(timeline.proposals).to.deep.equal([change]);
  });

  it('the run is found by a record named in its words, as its row is, and not by one that was only counted', () => {
    // As the worker journals a preview "directly under" that record (`test_the_journal_names_what_the_words_name`).
    const cited = { callId: 'c1', knownRecordIds: ['', 'counted-1', 'epic-1'], knownRecordNames: [{ id: 'epic-1', name: PERSON }] };
    expect(journalRecordIds('x.pipeshub.citations.recorded', cited)).to.deep.equal(['epic-1']);
  });

  it('once a record its run read is deleted, no word of it is left in the journal or in what is made from it', () => {
    const gone = new Set(['r1']);
    const redacted = redactEventData('x.pipeshub.dashboard.proposed', PROPOSAL, gone, true)!;
    expect(redacted.data).to.deep.equal({ proposalId: 'dpr_1', definition: {} });
    expect(redactEventData('x.pipeshub.dashboard.proposed', redacted.data, gone, true), 'done once').to.equal(null);
    expect(redactEventData('x.pipeshub.dashboard.proposed', PROPOSAL, gone, false), 'another run').to.equal(null);
    const after = journal(ANSWERED).map((event) => ({
      ...event,
      data: redactEventData(event.type, event.data as Record<string, unknown>, gone, true)?.data ?? event.data,
    })) as JournalEvent[];
    expect(holds(runTranscript(after, RUN))).to.deep.equal([]);
  });

  it('a step is known for one of theirs by every name the call may bear', () => {
    const asked = { definition: DEFINITION };
    const through = (name: unknown, args: unknown = asked) => JSON.stringify({ arguments: args, name });
    const step = (toolName: string, args: unknown = JSON.stringify(asked)) => holdsDashboard([{ type: 'tool_call', toolName, args }]);
    for (const name of ['dashboards__preview', 'dashboards__propose', 'dashboards__previewdashboards__preview', 'dashboards']) {
      expect(step(name), name).to.equal(true);
      expect(step('call_tool', through(name)), `${name}, through call_tool`).to.equal(true);
      expect(step('call_tool', through('call_tool', { name, arguments: asked })), `${name}, wrapped twice`).to.equal(true);
    }
    expect(step('call_tool', through('dashboards__propose').slice(0, 40)), 'arguments that were cut').to.equal(true);
    for (const args of [through('knowledgegraph__search', { query: 'dashboards__propose' }), '{}', 'null'])
      expect(step('call_tool', args), args).to.equal(false);
    for (const name of ['knowledgegraph__search', 'dashboards_of_others', 'my__dashboards__preview'])
      expect(step(name), name).to.equal(false);
  });

  it('a worker proposes only under a Node that keeps it from others: this one', () => {
    expect(NODE_CAPABILITIES.features).to.include('dashboard_proposals');
  });
});
