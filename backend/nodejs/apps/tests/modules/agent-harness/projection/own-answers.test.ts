/**
 * Whether a finished run's views still show its actor what it did: they show no more than their chat shows of the
 * answer the run wrote. A child follows its root run, and what nothing confirms is hidden. A run still going is hidden
 * from its asker unless a check says that every source it rests on is open to them.
 */
import { expect } from 'chai';
import sinon from 'sinon';
import {
  hiddenRunEvents,
  OwnRunViews,
  type OwnAnswerCheck,
  VIEW_WAIT_MS,
} from '../../../../src/modules/agent-harness/application/own-answers';
import { RunActivityService } from '../../../../src/modules/agent-harness/application/run-activity-service';
import { RunFollowupsService } from '../../../../src/modules/agent-harness/application/run-followups-service';
import { JobBriefService } from '../../../../src/modules/agent-harness/application/job-briefs';
import { RunListService } from '../../../../src/modules/agent-harness/application/run-lists';
import { LIVE_CHECK_WAIT_MS, RunTimelineService } from '../../../../src/modules/agent-harness/application/run-timeline-service';
import { SessionWorkspaceService } from '../../../../src/modules/agent-harness/application/session-workspace-service';
import { SharedCitationService } from '../../../../src/modules/agent-harness/application/shared-citations';
import { InMemoryRecordReadAccess } from '../../../../src/modules/agent-harness/adapters/in-memory-record-access';
import { HarnessNotFoundError } from '../../../../src/modules/agent-harness/domain/errors';
import type { HarnessRun } from '../../../../src/modules/agent-harness/domain/execution';
import { silentHarnessLogger } from '../../../../src/modules/agent-harness/application/harness-log';
import { CitationAccess } from '../../../../src/modules/agent-harness/projection/citation-access';
import { type CheckedSource, sourceKey } from '../../../../src/modules/agent-harness/projection/citation-source';
import { addressSource, LAST_WAIT_MS, type OwnSourceCheck } from '../../../../src/modules/agent-harness/projection/live-sources';
import { ActivityJournal } from '../support/activity-journal';
import { workspaceCode } from '../support/workspace-repository-contract';
import { workspaceWorld } from '../support/slash2-workspace-world';

const run = (runId: string, over: Partial<HarnessRun> = {}): HarnessRun =>
  ({ runId, orgId: 'org-1', sessionId: 'ses-1', actorId: 'user-1', status: 'completed', ...over }) as HarnessRun;
const verdicts = (shown: string[], absent: string[] = []) => ({ shown: new Set(shown), absent: new Set(absent) });
const childOf = (runId: string, over: Partial<HarnessRun> = {}) => ({
  parent: { runId, invocationId: 't1.0', depth: 1 },
  ...over,
});

describe("a finished run's views follow the answer its actor's chat shows", () => {
  afterEach(() => sinon.restore());

  const views = (runs: HarnessRun[], check: OwnAnswerCheck | undefined) =>
    new OwnRunViews(
      { get: async (orgId, runId) => runs.find((r) => r.orgId === orgId && r.runId === runId) ?? null },
      () => check,
    );

  it('hidden when the chat does not show its answer, shown when it does', async () => {
    const check = sinon.stub().resolves(verdicts(['run-1']));
    const own = views([], check);
    expect(await own.hidden(run('run-1'))).to.equal(false);
    expect(await own.hidden(run('run-2', { agentKey: 'agent-1' }))).to.equal(true);
    expect(check.secondCall.args[0]).to.deep.equal({
      orgId: 'org-1',
      userId: 'user-1',
      answers: [{ sessionId: 'ses-1', runId: 'run-2', agentKey: 'agent-1' }],
    });
  });

  it('a check that fails hides it', async () => {
    expect(await views([], sinon.stub().rejects(new Error('down'))).hidden(run('run-1'))).to.equal(true);
  });

  it('asked to be sure, it throws for what could not be checked, and only for that', async () => {
    const unconfirmed = { ...verdicts([]), unconfirmed: new Set(['run-1']) };
    for (const check of [sinon.stub().rejects(new Error('down')), sinon.stub().resolves(unconfirmed)]) {
      expect(await views([], check).hidden(run('run-1'))).to.equal(true);
      expect(await views([], check).hidden(run('run-1'), true).catch((error: unknown) => error)).to.be.instanceOf(Error);
    }
    expect(await views([], sinon.stub().resolves(verdicts([]))).hidden(run('run-1'), true)).to.equal(true);
    expect(await views([], sinon.stub().resolves(verdicts(['run-1']))).hidden(run('run-1'), true)).to.equal(false);
  });

  it('no answer of a run still going is asked about, and nothing is where no check is bound', async () => {
    const check = sinon.stub().resolves(verdicts([]));
    expect(await views([], check).hidden(run('run-1', { status: 'running' }))).to.equal(false);
    expect(check.called).to.equal(false);
    expect(await views([], undefined).hidden(run('run-1'))).to.equal(false);
  });

  it('a child follows its root run, however deep; one whose parent is gone, or of another org, is hidden', async () => {
    const root = run('root');
    const child = run('child', childOf('root'));
    const deep = run('deep', childOf('child'));
    const check = sinon.stub().resolves(verdicts([]));
    expect(await views([root, child], check).hidden(deep)).to.equal(true);
    expect(check.firstCall.args[0].answers[0].runId).to.equal('root');
    check.resolves(verdicts(['root']));
    expect(await views([root, child], check).hidden(deep)).to.equal(false);
    expect(await views([child], check).hidden(deep)).to.equal(true);
    expect(await views([run('root', { orgId: 'org-2' }), child], check).hidden(deep)).to.equal(true);
    // The request is still going: its finished child's sources were just read with its actor's access.
    check.resolves(verdicts([]));
    expect(await views([run('root', { status: 'running' }), child], check).hidden(deep)).to.equal(false);
  });

  it('a root stored with a null parent is a root, on its own and above its children', async () => {
    const root = run('root', { parent: null } as never);
    const own = views([root], sinon.stub().resolves(verdicts(['root'])));
    expect(await own.hidden(root)).to.equal(false);
    expect(await own.hidden(run('child', childOf('root')))).to.equal(false);
    expect(await views([root], sinon.stub().resolves(verdicts([]))).hidden(root)).to.equal(true);
  });

  it('several runs are asked about once, for the person reading them', async () => {
    const root = run('root');
    const check = sinon.stub().resolves(verdicts(['root']));
    const hidden = await views([root], check).hiddenAmong(
      [run('a', childOf('root')), run('b', childOf('root')), run('c', childOf('gone'))],
      'reader',
    );
    expect([...hidden]).to.deep.equal(['c']);
    expect(check.calledOnce).to.equal(true);
    expect(check.firstCall.args[0]).to.deep.include({ userId: 'reader' });
    expect(check.firstCall.args[0].answers).to.have.length(1);
  });

  it('files: a hidden run’s are kept back; one with no answer in the chat goes with them, and never alone', async () => {
    const runs = [run('shown'), run('lost'), run('left'), run('live', { status: 'running' })];
    const check = sinon.stub().resolves(verdicts(['shown'], ['left']));
    const all = ['shown', 'lost', 'left', 'live', 'unknown'];
    expect([...(await views(runs, check).filesHidden('org-1', all, 'user-1'))].sort()).to.deep.equal(['left', 'lost', 'unknown']);
    check.resolves(verdicts(['shown', 'lost'], ['left']));
    expect([...(await views(runs, check).filesHidden('org-1', all, 'user-1'))]).to.deep.equal([]);
    check.rejects(new Error('down'));
    expect((await views(runs, check).filesHidden('org-1', ['shown'], 'user-1')).has('shown')).to.equal(true);
  });

  it('a removed source keeps its own wording: the ending says so', () => {
    const [kept] = hiddenRunEvents([
      { type: 'x.pipeshub.answer.finalized', data: { outcome: 'answered', answer: 'x', partTexts: ['x'], citations: [], sourceRemoved: true } } as never,
    ]);
    expect(kept!.data).to.deep.equal({ outcome: 'answered', sourceRemoved: true, answer: '', partTexts: [], citations: [] });
  });

  it('the activity of a run that ends while it is watched: judged again then, and what was shown of it goes', async () => {
    const written = journal();
    const ending = written.events.pop()!;
    const events = [...written.events];
    let now = run('run-1', { status: 'running' });
    const hidden = sinon.stub().callsFake(async (of: HarnessRun) => of.status !== 'running');
    let changed: () => void = () => undefined;
    let body = '';
    const stream = new RunActivityService({
      executions: { get: async () => now },
      ...reading(events),
      tail: { watch: (_org: string, _run: string, on: () => void) => ((changed = on), { close: () => undefined }) },
      bus: null,
      ownRuns: { hidden },
    } as never).stream(run('run-1', { status: 'running' }), {
      write: (chunk: string) => ((body += chunk), true),
      end: () => undefined,
      onDrain: () => undefined,
      pending: 0,
    } as never);
    while (!body.includes('event: snapshot')) await new Promise((resolve) => setImmediate(resolve));
    expect(hidden.called).to.equal(false);
    const before = body.length;
    events.push(ending);
    now = run('run-1');
    changed();
    await stream.done;
    expect(hidden.calledOnce).to.equal(true);
    const after = body.slice(before);
    expect(after).to.include('event: end');
    expect(after).to.not.include(SECRET);
    expect(after).to.not.include('c-1');
  });

  const SECRET = 'budget is 4.2M';
  const journal = (): ActivityJournal => {
    const written = new ActivityJournal('run-1', 'ses-1', 'org-1');
    written.turn(1, [{ callId: 'c-1', name: 'search', args: { q: SECRET } }]);
    written.add('x.pipeshub.tool.result_presented', { callId: 'c-1', status: 'completed', content: SECRET, resultSummary: SECRET });
    written.add('x.pipeshub.citations.recorded', { callId: 'c-1', toolRecords: [{ recordId: 'rec-1' }] });
    written.add('x.pipeshub.answer.finalized', {
      outcome: 'answered',
      answer: SECRET,
      partTexts: [SECRET],
      citations: [{ chunkIndex: 1, content: SECRET, metadata: { recordId: 'rec-1' } }],
      reasoning: [{ turnIndex: 0, content: SECRET }],
      confidence: 'High',
    });
    written.add('run.completed', { outcome: 'answered' }, 'node');
    return written;
  };

  it('keeps of a hidden run only that it ran and how it ended', () => {
    const kept = hiddenRunEvents([
      ...journal().events,
      { type: 'run.failed', data: { errorType: 'tool_failed', message: SECRET } } as never,
    ]);
    expect(kept.map((e) => e.type)).to.deep.equal(['x.pipeshub.answer.finalized', 'run.completed', 'run.failed']);
    expect(kept[0]!.data).to.deep.equal({ outcome: 'answered', answer: '', partTexts: [], citations: [] });
    expect(kept[2]!.data).to.deep.equal({ errorType: 'tool_failed' });
    expect(JSON.stringify(kept)).to.not.include(SECRET);
  });

  const scope = { orgId: 'org-1', actorId: 'user-1', sessionId: 'ses-1' };
  const access = (of: HarnessRun) => ({
    streamAccess: async () => ({ run: of, access: { audience: 'owner' } as never }),
  });
  const reading = (events: ActivityJournal['events']) => ({
    journal: {
      readRun: async (_org: string, runId: string, after: number, limit: number) =>
        events.filter((e) => e.runId === runId && e.seq > after).slice(0, limit),
    },
    journals: { resolve: async (all: ActivityJournal['events']) => all } as never,
  });
  const timeline = (
    hidden: boolean,
    readable: string[] = [],
    status = 'completed',
    failWith?: 'unavailable',
    records = new InMemoryRecordReadAccess(),
  ) => {
    if (failWith !== undefined) records.failWith = failWith;
    for (const id of readable) records.grant('Bearer owner', id);
    return new RunTimelineService({
      runs: access(run('run-1', { status: status as never, followups: [{ text: SECRET }] as never })),
      ...reading(journal().events),
      workspaces: null,
      ledger: null,
      ownRuns: { hidden: async () => hidden },
      citations: new SharedCitationService(records, silentHarnessLogger),
    }).timeline(scope, 'run-1', 'Bearer owner');
  };

  it('its timeline: only its status once hidden', async () => {
    const view = await timeline(true, ['rec-1']);
    expect(view).to.deep.include({ runId: 'run-1', status: 'completed', parts: [], followups: [], children: [] });
    expect(JSON.stringify(view)).to.not.include(SECRET);
  });

  for (const status of ['completed', 'running', 'waiting_approval']) {
    it(`its timeline, shown (${status}): without the results of a call that read what the caller cannot open now`, async () => {
      const shown = await timeline(false, ['rec-1'], status);
      expect(shown.parts.find((p) => p['toolCallId'] === 'c-1')).to.have.property('resultPreview', SECRET);
      expect(JSON.stringify(shown.answer)).to.include(SECRET);
      // Closed since, or the check can't be made: each read of the timeline asks again.
      for (const lost of [await timeline(false, [], status), await timeline(false, ['rec-1'], status, 'unavailable')]) {
        const call = lost.parts.find((p) => p['toolCallId'] === 'c-1');
        expect(call).to.include({ toolCallId: 'c-1' });
        for (const field of ['resultPreview', 'resultSummary', 'resultView']) expect(call).to.not.have.property(field);
        expect(JSON.stringify(lost.answer)).to.not.include(SECRET);
      }
    });
  }

  it("a running run's timeline does not wait for a check that hangs: it answers as when the check can't be made", async () => {
    const failed = await timeline(false, ['rec-1'], 'running', 'unavailable');
    const clock = sinon.useFakeTimers();
    const hanging = new InMemoryRecordReadAccess();
    sinon.stub(hanging, 'decide').returns(new Promise(() => undefined));
    const reading = timeline(false, ['rec-1'], 'running', undefined, hanging);
    await clock.tickAsync(LIVE_CHECK_WAIT_MS);
    expect(await Promise.race([reading, Promise.resolve('still waiting')])).to.deep.equal(failed);
    expect(clock.countTimers()).to.equal(0);

    // One that has ended waits for its check, as before.
    let ended = false;
    void timeline(false, ['rec-1'], 'completed', undefined, hanging).then(() => (ended = true));
    await clock.tickAsync(LIVE_CHECK_WAIT_MS * 2);
    expect(ended).to.equal(false);
  });

  it('its steps and command logs are not found once hidden', async () => {
    const service = new RunActivityService({
      setting: { enabled: async () => true },
      runs: access(run('run-1')),
      ...reading(journal().events),
      ownRuns: { hidden: async () => true },
    } as never);
    for (const read of [service.step(scope, 'run-1', 'c-1'), service.log(scope, 'run-1', 'cmd-1')]) {
      expect(await read.catch((error: unknown) => error)).to.be.instanceOf(HarnessNotFoundError);
    }
  });

  it('its suggested questions are none once hidden, without waiting for any', async () => {
    const followups = (hidden: boolean) =>
      new RunFollowupsService({
        runs: access(run('run-1', { followups: [{ text: SECRET }] as never })),
        ownRuns: { hidden: async () => hidden },
      } as never).read(scope, 'run-1', 5_000);
    expect(await followups(true)).to.deep.equal([]);
    expect(await followups(false)).to.have.length(1);
  });

  it('nor once its answer is hidden while the read waited for them', async () => {
    const asked: string[] = [];
    const read = (hiddenAtEnd: boolean) => {
      const ended = run('run-1', { followups: [{ text: SECRET }] as never });
      return new RunFollowupsService({
        runs: access(run('run-1', { status: 'running' })),
        executions: { get: async () => ended },
        bus: null,
        ownRuns: { hidden: async (of: HarnessRun) => (asked.push(of.status), of.status === 'completed' && hiddenAtEnd) },
      } as never).read(scope, 'run-1', 5_000);
    };
    expect(await read(true)).to.deep.equal([]);
    expect(await read(false)).to.have.length(1);
    expect(asked).to.deep.equal(['running', 'completed', 'running', 'completed']);
  });

  it("the person's run list names no title of a job whose request's answer is hidden", async () => {
    const jobs = ['job-1', 'job-2'].map((id) =>
      run(id, { ...childOf('root'), createdAt: 1, updatedAt: 1, outcome: null, input: { query: `Goal of ${id}` } as never }),
    );
    const { runs } = await new RunListService({
      runs: {
        personRuns: async () => jobs.map((job) => ({ run: job, engine: null })),
        openRunsOfSessions: async () => [],
        lastEndedRuns: async () => [],
        sessionJobs: async () => [],
      },
      seen: { read: async () => new Map() } as never,
      access: { assertReader: async () => undefined } as never,
      inputs: { open: async (sealed) => sealed },
      ownRuns: { hiddenAmong: async () => new Set(['job-1']) },
    }).personRuns({ orgId: 'org-1', actorId: 'user-1' }, {});
    expect(runs.map((r) => [r.runId, r.title])).to.deep.equal([
      ['job-1', undefined],
      ['job-2', 'Goal of job-2'],
    ]);
  });
});

describe("a run still going, in its asker's views, once a source it rests on is closed to them", () => {
  const TITLE = 'MARK-title';
  const scope = { orgId: 'org-1', actorId: 'user-1', sessionId: 'ses-1' };
  const running = (over: Partial<HarnessRun> = {}) => run('run-1', { status: 'running', ...over });
  let closed: string[];
  let fails: boolean;
  let hangs: boolean;
  /** How long the check takes. */
  let takes: number;
  let asked: Array<Parameters<OwnSourceCheck>[0]>;
  /** What the asker brought to the chat; null: it can't be told. */
  let brought: string[] | null;
  let events: ActivityJournal['events'];
  let runs: HarnessRun[];
  let shown: string[];
  let changed: () => void;
  let clock: sinon.SinonFakeTimers;

  const reads = (of: ActivityJournal, callId: string, recordIds: string[], over: Record<string, unknown> = {}) => {
    of.turn(1, [{ callId, name: 'search', args: { q: `MARK-input-${callId}` } }]);
    of.add('x.pipeshub.tool.call_presented', { callId, toolName: 'search', argsJson: `{"q":"MARK-input-${callId}"}`, argsSummary: TITLE });
    of.add('x.pipeshub.tool.result_presented', { callId, status: 'completed', content: 'MARK-result', resultSummary: 'MARK-result' });
    of.add('x.pipeshub.citations.recorded', { callId, knownRecordIds: recordIds, ...over });
  };
  beforeEach(() => {
    closed = [];
    fails = false;
    hangs = false;
    takes = 0;
    asked = [];
    brought = [];
    shown = [];
    changed = () => undefined;
    const written = new ActivityJournal('run-1', 'ses-1', 'org-1');
    reads(written, 'c-1', ['rec-1', 'rec-2']);
    events = written.events;
    runs = [running()];
    clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] });
  });
  afterEach(() => clock.restore());

  const check: OwnSourceCheck = async (of) => {
    asked.push(of);
    if (fails) throw new Error('down');
    if (hangs) await new Promise(() => undefined);
    if (takes > 0) await new Promise((resolve) => setTimeout(resolve, takes));
    const denied = new Set(of.recordIds.filter((id) => closed.includes(id)));
    return { open: new Set(of.recordIds.filter((id) => !denied.has(id))), denied };
  };
  const readRun = async (_org: string, runId: string, after: number, limit: number) =>
    events.filter((e) => e.runId === runId && e.seq > after).slice(0, limit);
  const views = () =>
    new OwnRunViews(
      { get: async (orgId, runId) => runs.find((r) => r.orgId === orgId && r.runId === runId) ?? null },
      () => async () => verdicts(shown),
      {
        readJournal: (of, after) => readRun(of.orgId, of.runId, after, 1000),
        check: () => check,
        brought: () => async () => {
          if (brought === null) throw new Error('down');
          return new Set(brought);
        },
      },
    );
  const deps = () => ({
    runs: { streamAccess: async () => ({ run: runs[0]!, access: { audience: 'owner' } as never }) },
    executions: { get: async () => runs[0]! },
    journal: { readRun },
    journals: { resolve: async (all: ActivityJournal['events']) => all } as never,
    citations: { decide: async () => CitationAccess.denyRecords(false) },
    ownRuns: views(),
  });
  const settled = async (ms = 0) => {
    await clock.tickAsync(ms);
    for (let i = 0; i < 20; i += 1) await new Promise((resolve) => setImmediate(resolve));
  };
  const journals = (callId: string, recordIds: string[]) => {
    const later = new ActivityJournal('run-1', 'ses-1', 'org-1');
    reads(later, callId, recordIds);
    events = [...events, ...later.events.map((e) => ({ ...e, seq: e.seq + 100 }))];
    changed();
  };

  it('is asked about once for all that it and its children read or were given, for its asker', async () => {
    const child = new ActivityJournal('run-2', 'ses-1', 'org-1');
    child.add('x.pipeshub.citations.recorded', { callId: 'x', knownRecordIds: ['rec-child'] });
    events = [...events, { ...events[0]!, seq: 90, type: 'child.spawned', data: { childRunId: 'run-2' } }, ...child.events];
    runs = [running({ sourcesGiven: { recordIds: ['rec-old'], complete: true } }), run('run-2', childOf('run-1') as Partial<HarnessRun>)];
    expect(await views().hidden(runs[0]!)).to.equal(false);
    expect(asked).to.have.length(1);
    expect(asked[0]).to.include({ orgId: 'org-1', userId: 'user-1' });
    expect([...asked[0]!.recordIds].sort()).to.deep.equal(['rec-1', 'rec-2', 'rec-child', 'rec-old']);
    for (const id of ['rec-2', 'rec-child', 'rec-old']) {
      closed = [id];
      expect(await views().hidden(runs[0]!), id).to.equal(true);
      expect(await views().hidden(runs[1]!), `its child, ${id}`).to.equal(true);
    }
    expect(clock.countTimers(), 'no timer is left behind').to.equal(0);
  });

  it('is hidden while its check fails, and when it takes longer than a view waits, as a finished run is', async () => {
    fails = true;
    expect(await views().hidden(runs[0]!)).to.equal(true);
    fails = false;
    hangs = true;
    let hidden: boolean | undefined;
    void views().hidden(runs[0]!).then((is) => (hidden = is));
    await settled(VIEW_WAIT_MS - 1);
    expect(hidden).to.equal(undefined);
    await settled(1);
    expect(hidden).to.equal(true);
    hangs = false;
    expect(await views().hidden(runs[0]!)).to.equal(false);
  });

  it("a service agent's read, or a run that rests on nothing hides nothing", async () => {
    closed = ['rec-1'];
    const agents = new ActivityJournal('run-1', 'ses-1', 'org-1');
    reads(agents, 'c-1', ['rec-1'], { asAgent: true });
    for (const none of [agents.events, []]) {
      events = none;
      expect(await views().hidden(runs[0]!)).to.equal(false);
    }
    expect(asked).to.deep.equal([]);
  });

  it("a service agent's read of what the asker brought is theirs to lose; not known what they brought, it is hidden", async () => {
    const agents = new ActivityJournal('run-1', 'ses-1', 'org-1');
    reads(agents, 'c-1', ['rec-1', 'rec-2'], { asAgent: true });
    events = agents.events;
    brought = ['rec-1'];
    for (const [id, isHidden] of [['rec-1', true], ['rec-2', false]] as const) {
      closed = [id];
      expect(await views().hidden(runs[0]!), id).to.equal(isHidden);
    }
    closed = [];
    brought = null;
    expect(await views().hidden(runs[0]!)).to.equal(true);
    closed = ['rec-2'];
    brought = [];
    const sent = new ActivityJournal('run-1', 'ses-1', 'org-1');
    sent.add('input.queued', { recordIds: ['rec-2'] });
    events = [...events, ...sent.events.map((e) => ({ ...e, seq: e.seq + 100 }))];
    expect(await views().hidden(runs[0]!), 'brought while it worked').to.equal(true);
  });

  it('is not its last word: open again it shows, and its end is judged by its answer in the chat', async () => {
    const own = views();
    closed = ['rec-1'];
    expect(await own.hidden(runs[0]!)).to.equal(true);
    closed = [];
    expect(await own.hidden(runs[0]!)).to.equal(false);
    closed = ['rec-1'];
    shown = ['run-1'];
    expect(await own.hidden(run('run-1'))).to.equal(false);
    closed = [];
    shown = [];
    expect(await own.hidden(run('run-1'))).to.equal(true);
  });

  /** `read` shows the marked words only while every source is open to the asker and a check says so. */
  const shownOnlyWhileOpen = async (read: () => Promise<boolean>) => {
    expect(await read(), 'open').to.equal(true);
    closed = ['rec-1'];
    expect(await read(), 'closed').to.equal(false);
    closed = [];
    fails = true;
    expect(await read(), 'the check fails').to.equal(false);
    fails = false;
    hangs = true;
    let late: boolean | undefined;
    void read().then((is) => (late = is));
    await settled(VIEW_WAIT_MS);
    expect(late, 'the check hangs').to.equal(false);
    hangs = false;
    expect(await read(), 'open again').to.equal(true);
  };
  const goal = (id: string, over: Partial<HarnessRun> = {}) =>
    run(id, { ...childOf('run-1'), status: 'running', createdAt: 1, updatedAt: 1, outcome: null, input: { query: `MARK-goal-${id}` } as never, ...over } as Partial<HarnessRun>);

  it('the titles of its jobs in a list of runs: one check for all of them, for the person who reads', async () => {
    runs = [running(), goal('job-1'), goal('job-2', { status: 'completed' })];
    const list = new RunListService({
      runs: {
        personRuns: async () => runs.slice(1).map((job) => ({ run: job, engine: null })),
        openRunsOfSessions: async () => [],
        lastEndedRuns: async () => [],
        sessionJobs: async () => [],
      },
      seen: { read: async () => new Map() } as never,
      access: { assertReader: async () => undefined } as never,
      inputs: { open: async (sealed) => sealed },
      ownRuns: views(),
    });
    const read = async () => JSON.stringify(await list.personRuns({ orgId: 'org-1', actorId: 'user-1' }, {})).includes('MARK-goal');
    await shownOnlyWhileOpen(read);
    asked = [];
    await read();
    expect(asked).to.have.length(1);
    await views().hiddenAmong(runs, 'reader');
    expect(asked[1]).to.include({ orgId: 'org-1', userId: 'reader' });
  });

  it("its jobs' goals, their briefs and what one was re-planned into", async () => {
    runs = [running(), goal('job-1'), goal('job-2')];
    const listed = [
      { run: runs[1]!, engine: null, continuesRunId: null },
      { run: runs[2]!, engine: null, continuesRunId: 'job-1' },
    ];
    const briefs = new JobBriefService({
      runs: { streamAccess: async (_scope: unknown, id: string) => ({ run: runs.find((r) => r.runId === id)!, access: { audience: 'owner' } as never }) },
      executions: { get: async (_org: string, id: string) => runs.find((r) => r.runId === id) ?? null },
      subjects: { readClaimSubject: async () => null },
      ownRuns: views(),
      jobs: { sessionJobs: async () => listed },
      inputs: { open: async (sealed: unknown) => sealed },
      timelines: { goalChanges: async () => [] },
    } as never);
    const says = (read: Promise<unknown>) => read.then((view) => JSON.stringify(view).includes('MARK-goal'), (error: unknown) => {
      expect(error).to.be.instanceOf(HarnessNotFoundError);
      return false;
    });
    await shownOnlyWhileOpen(() => says(briefs.requestJobs(scope, 'run-1')));
    await shownOnlyWhileOpen(() => says(briefs.history(scope, 'job-1')));
  });

  it('the files it wrote: not listed and not opened, while those of another run stay', async () => {
    const w = workspaceWorld();
    const writes = w.run('run-1');
    const earlier = w.run('run-0');
    await w.write(earlier, { 'mine.txt': 'mine' });
    await w.write(writes, { 'facts.txt': 'the facts' });
    runs = [writes, { ...earlier, status: 'completed' } as HarnessRun];
    shown = ['run-0'];
    const at = { orgId: 'org-1', sessionId: writes.sessionId, actorId: writes.actorId };
    const reader = new SessionWorkspaceService(
      { findStreamAccess: async () => ({ audience: 'owner' }) } as never,
      w.workspaces,
      async () => async (entry) => Buffer.from(entry.path),
      undefined,
      undefined,
      views(),
    );
    await shownOnlyWhileOpen(async () => {
      const paths = (await reader.files(at, {})).files.map((f) => f.path);
      expect(paths).to.include('mine.txt');
      return paths.includes('facts.txt');
    });
    await shownOnlyWhileOpen(() =>
      reader.file(at, { path: 'facts.txt' }).then(() => true, async (error: unknown) => {
        expect(await workspaceCode(Promise.reject(error as Error))).to.equal('WORKSPACE_PATH_NOT_FOUND');
        return false;
      }),
    );
  });

  it('several running requests: one check for all they rest on, and each is judged by its own', async () => {
    const given = (id: string, over: Partial<HarnessRun> = {}) => run(id, { status: 'running', sourcesGiven: { recordIds: [`rec-${id}`], complete: true }, ...over });
    runs = [given('a'), given('b'), given('c')];
    closed = ['rec-b'];
    expect([...(await views().hiddenAmong(runs))]).to.deep.equal(['b']);
    expect(asked.map((of) => of.recordIds)).to.deep.equal([['rec-a', 'rec-b', 'rec-c']]);
    asked = [];
    await views().hiddenAmong([given('a'), given('d', { actorId: 'user-2' })]);
    expect(asked.map((of) => [of.userId, of.recordIds])).to.deep.equal([['user-1', ['rec-a']], ['user-2', ['rec-d']]]);
  });

  it('the files it wrote, for the chat owner who did not ask: what was read unused, picked or read as an agent counts too', async () => {
    const agents = new ActivityJournal('run-1', 'ses-1', 'org-1');
    reads(agents, 'c-1', ['rec-agent'], { asAgent: true });
    events = agents.events;
    runs = [running({ sourcesGiven: { recordIds: ['rec-used'], read: ['rec-unused'], unopened: ['rec-picked'], complete: true } })];
    for (const id of ['rec-used', 'rec-unused', 'rec-picked', 'rec-agent']) {
      closed = [id];
      expect((await views().filesHidden('org-1', ['run-1'], 'owner')).has('run-1'), id).to.equal(true);
      expect((await views().filesHidden('org-1', ['run-1'], 'user-1')).has('run-1'), `${id}, its asker`).to.equal(id === 'rec-used');
    }
    closed = [];
    expect((await views().filesHidden('org-1', ['run-1'], 'owner')).size).to.equal(0);
  });

  describe('its files, for the chat owner who did not ask, when what it rests on is not all named', () => {
    const whole = { recordIds: ['rec-used'], complete: true };
    const read = (data: Record<string, unknown>) => {
      const written = new ActivityJournal('run-1', 'ses-1', 'org-1');
      written.add('x.pipeshub.citations.recorded', { callId: 'c-1', ...data });
      return written.events;
    };
    const live = { complete: true, sources: [{ kind: 'live', connector: 'DRIVE', externalRecordId: 'f' }] };
    const hiddenFor = async (who: string) => (await views().filesHidden('org-1', ['run-1'], who)).has('run-1');
    const cases: Array<[string, HarnessRun['sourcesGiven'], ActivityJournal['events'], boolean]> = [
      ['the list it was given is incomplete', { ...whole, complete: false }, [], true],
      ['or was too long to keep', { ...whole, complete: false, tooMany: true }, [], true],
      ['not all that the earlier runs read is named', { ...whole, readCut: true }, [], true],
      ['a list that says it names all the same', { ...whole, readCut: true, allNamed: true }, [], false],
      ['it read a live item', whole, read({ toolRecords: [{ recordId: 'live:abc' }] }), true],
      ['it read something that names no record', whole, read({ toolRecords: [{ title: 'x' }] }), true],
      ['it read a chat message', whole, read({ toolRecords: [{ recordId: 'm', origin: 'CHAT', connector: 'CHAT', recordType: 'CHAT' }, 'x'] }), true],
      ['a skill it loaded was written from a live item', whole, read({ skillLabels: [{ skill: 's', label: live }] }), true],
      ['a whole list and a public page', whole, read({ toolRecords: [{ origin: 'WEB_SEARCH' }] }), false],
    ];
    for (const [name, sourcesGiven, journal, isHidden] of cases) {
      it(`${name}: ${isHidden ? 'kept back' : 'listed'}`, async () => {
        events = journal;
        runs = [running({ sourcesGiven })];
        expect(await hiddenFor('owner')).to.equal(isHidden);
      });
    }

    it('a record a skill it loaded was written from counts for them, not for the asker', async () => {
      events = read({ skillLabels: [{ skill: 's', label: { complete: true, sources: [{ kind: 'indexed', recordId: 'rec-skill' }] } }] });
      expect(await hiddenFor('owner')).to.equal(false);
      closed = ['rec-skill'];
      expect(await hiddenFor('owner')).to.equal(true);
      expect(await hiddenFor('user-1')).to.equal(false);
    });

    for (const [name, sourcesGiven, isHidden] of [
      ['an incomplete list', { ...whole, complete: false }, true],
      ['one too long to keep, by which their earlier answers are judged', { ...whole, complete: false, tooMany: true }, false],
      ['what earlier runs read, not all named', { ...whole, readCut: true }, false],
    ] as Array<[string, HarnessRun['sourcesGiven'], boolean]>) {
      it(`${name}: for the asker ${isHidden ? 'nothing shows' : 'it goes on'}, as of the finished answer`, async () => {
        events = [];
        runs = [running({ sourcesGiven })];
        expect(await hiddenFor('user-1')).to.equal(isHidden);
        expect(await views().hidden(runs[0]!)).to.equal(isHidden);
      });
    }

    it('a page it was given by its address, closed: hidden from the asker and from others', async () => {
      events = [];
      runs = [running({ sourcesGiven: { ...whole, urls: ['https://x.example/a'] } })];
      for (const who of ['user-1', 'owner']) {
        closed = [];
        expect(await hiddenFor(who)).to.equal(false);
        closed = [addressSource('https://x.example/a')];
        expect(await hiddenFor(who)).to.equal(true);
      }
    });

    it('what the asker read live is theirs: their own view stays', async () => {
      events = read({ toolRecords: [{ recordId: 'live:abc' }] });
      expect(await hiddenFor('user-1')).to.equal(false);
    });
  });

  it('a journal that can not be read names nothing: it is hidden', async () => {
    const own = new OwnRunViews(
      { get: async () => runs[0]! },
      () => async () => verdicts([]),
      { readJournal: async () => Promise.reject(new Error('down')), check: () => check },
    );
    expect(await own.hidden(runs[0]!)).to.equal(true);
    expect([...(await own.hiddenAmong(runs))]).to.deep.equal(['run-1']);
  });

  it("its timeline, a step and a command log: as a hidden run's, and back when it is open again", async () => {
    const timeline = () => new RunTimelineService({ ...deps(), workspaces: null, ledger: null } as never).timeline(scope, 'run-1');
    const panel = () => new RunActivityService({ ...deps(), setting: { enabled: async () => true } } as never);
    const refused = async (read: Promise<unknown>) => (await read.catch((error: unknown) => error)) instanceof HarnessNotFoundError;
    expect(JSON.stringify(await timeline())).to.include('MARK-input-c-1').and.to.include(TITLE);
    expect(await panel().step(scope, 'run-1', 'c-1')).to.have.property('toolCallId', 'c-1');
    closed = ['rec-1'];
    const view = await timeline();
    expect(view).to.deep.include({ runId: 'run-1', status: 'running', parts: [], children: [] });
    expect(JSON.stringify(view)).to.not.include('MARK');
    expect(await refused(panel().step(scope, 'run-1', 'c-1'))).to.equal(true);
    expect(await refused(panel().log(scope, 'run-1', 'cmd-1'))).to.equal(true);
    closed = [];
    expect(JSON.stringify(await timeline())).to.include('MARK-input-c-1');
    fails = true;
    expect(await timeline()).to.deep.equal(view);
    expect(await refused(panel().step(scope, 'run-1', 'c-1'))).to.equal(true);
  });

  describe('its activity', () => {
    const watch = async (bus: unknown = null, over: Record<string, unknown> = {}) => {
      const sent: string[] = [];
      const handle = new RunActivityService({
        ...deps(),
        tail: { watch: (_org: string, _run: string, on: () => void) => ((changed = on), { close: () => undefined }) },
        bus,
        ...over,
      } as never).stream(runs[0]!, { write: (chunk: string) => (sent.push(chunk), true), end: () => undefined, onDrain: () => undefined, pending: 0 } as never);
      await settled();
      await settled(VIEW_WAIT_MS);
      return { handle, sent, snapshots: () => sent.filter((c) => c.startsWith('event: snapshot')) };
    };

    it('what it showed goes within one interval, with nothing journalled meanwhile, and no later step comes', async () => {
      const { handle, snapshots } = await watch();
      expect(snapshots().at(-1)).to.include(TITLE);
      closed = ['rec-2'];
      await settled(5000);
      expect(snapshots().at(-1)).to.include('"status":"running"').and.to.not.include('MARK');
      journals('c-2', ['rec-3']);
      await settled(5000);
      expect(snapshots().at(-1)).to.not.include('MARK').and.to.not.include('c-2');
      handle.close();
      expect(clock.countTimers()).to.equal(0);
    });

    for (const isShown of [false, true]) {
      it(`a step's line, title and input that name a file: in no snapshot after the loss, a failing check included; its saved answer is ${isShown ? 'shown' : 'hidden'}`, async () => {
        const written = new ActivityJournal('run-1', 'ses-1', 'org-1');
        const step = { callId: 'c-1', toolName: 'search' };
        written.turn(1, [{ callId: 'c-1', name: 'search', args: { q: 'INPUT-Plan.pdf' } }]);
        written.add('x.pipeshub.tool.call_presented', { ...step, argsJson: '{"q":"INPUT-Plan.pdf"}', argsSummary: 'TITLE-Plan.pdf' });
        written.add('x.pipeshub.tool.result_presented', { callId: 'c-1', status: 'completed', content: 'x', resultSummary: 'Found 10 entities: LINE-Plan.pdf' });
        written.add('x.pipeshub.citations.recorded', { callId: 'c-1', knownRecordIds: ['rec-1'] });
        events = written.events;
        const decide = async (_viewer: unknown, sources: CheckedSource[]) =>
          CitationAccess.from(new Map(sources.map((of) => [sourceKey(of), 'recordId' in of && closed.includes(of.recordId) ? 'denied' : 'shown'])));
        const { handle, snapshots } = await watch(null, { citations: { decide } });
        expect(snapshots().at(-1)).to.include('LINE-Plan.pdf').and.to.include('TITLE-Plan.pdf');
        closed = ['rec-1'];
        await settled(5000);
        const before = snapshots().length;
        for (let i = 0; i < 10; i += 1) {
          if (i === 5) fails = true;
          journals(`c-${i + 2}`, [`rec-${i + 3}`]);
          events = events.map((e, at) => ({ ...e, seq: at + 1 }));
          await settled(2500);
        }
        shown = isShown ? ['run-1'] : [];
        runs = [run('run-1')];
        events = [...events, { ...events[0]!, seq: events.length + 1, type: 'run.completed', writer: 'node', data: { outcome: 'answered' } }];
        changed();
        await settled();
        await handle.done;
        const after = snapshots().slice(before - 1);
        expect(after.length).to.be.greaterThan(10);
        const last = after.pop()!;
        expect(after.join('')).to.not.include('Plan.pdf').and.to.not.include('MARK');
        // The saved answer decides at the end: the step's own words are back with it, never what a closed file gave.
        expect(last.includes('TITLE-Plan.pdf')).to.equal(isShown);
        expect(last).to.not.include('LINE-Plan.pdf');
      });
    }

    it('a client that leaves while the first check is awaited leaves nothing followed, and gets nothing more', async () => {
      hangs = true;
      const followed: string[] = [];
      const on = (what: string) => () => (followed.push(what), { close: () => undefined });
      const sent: string[] = [];
      const handle = new RunActivityService({
        ...deps(),
        tail: { watch: on('tail') },
        bus: { read: async () => ({ deltas: [], cursor: '' }), follow: on('bus') },
      } as never).stream(runs[0]!, { write: (chunk: string) => (sent.push(chunk), true), end: () => undefined, onDrain: () => undefined, pending: 0 } as never);
      await settled(100);
      expect(asked).to.have.length(1);
      handle.close();
      await settled(VIEW_WAIT_MS);
      expect([followed, sent]).to.deep.equal([[], []]);
      // The check that is out keeps its own limit, once; no clock goes on beside it.
      await settled(LAST_WAIT_MS);
      expect([followed, sent, clock.countTimers()]).to.deep.equal([[], [], 0]);
    });

    it('opened after the loss it never shows a step', async () => {
      closed = ['rec-1'];
      const lost = await watch();
      expect(lost.snapshots()).to.not.have.length(0);
      expect(lost.snapshots().join('')).to.not.include('MARK');
      lost.handle.close();
    });

    for (const how of ['fails', 'hangs'] as const) {
      it(`opened while the check ${how} it shows no step, then all once a check answers; a later failure hides none`, async () => {
        const frame = (kind: string, data: Record<string, unknown>, n: number) => ({ runId: 'run-1', fence: 1, modelAttempt: 1, n, kind, data: { commandId: 'cmd-1', ...data } });
        let live: (frames: unknown[]) => void = () => undefined;
        const bus = {
          read: async () => ({ deltas: [], cursor: '' }),
          follow: (_run: string, _cursor: string, on: typeof live) => ((live = on), { close: () => undefined }),
        };
        const written = new ActivityJournal('run-1', 'ses-1', 'org-1');
        reads(written, 'c-1', ['rec-1']);
        written.add('x.pipeshub.command.started', { commandId: 'cmd-1', invocationId: 'c-1', cmd: 'MARK-cmd' });
        events = written.events;
        fails = how === 'fails';
        hangs = how === 'hangs';
        const { handle, snapshots, sent } = await watch(bus);
        live([frame('command_started', { command: 'MARK-cmd' }, 1), frame('command_output', { stream: 'stdout', text: 'MARK-output' }, 2)]);
        await settled();
        journals('c-2', ['rec-3']);
        await settled(20_000);
        expect(snapshots().at(-1)).to.include('"status":"running"');
        expect(sent.join('')).to.not.include('MARK');
        fails = false;
        hangs = false;
        await settled(30_000);
        expect(snapshots().at(-1)).to.include(TITLE).and.to.include('MARK-output');
        fails = true;
        journals('c-3', ['rec-1']);
        await settled(20_000);
        expect(snapshots().at(-1)).to.include(TITLE);
        handle.close();
      });
    }

    it('opened while a journal can not be read it shows no step, then all once it can; a later failure hides none', async () => {
      const spawned = { ...events[0]!, seq: 90, type: 'child.spawned', data: { childRunId: 'run-2' } };
      events = [...events, spawned];
      let isDown = true;
      const rule = new OwnRunViews(
        { get: async () => runs[0]! },
        () => async () => verdicts(shown),
        {
          readJournal: async (of, after) => {
            if (isDown && of.runId === 'run-2') throw new Error('down');
            return readRun(of.orgId, of.runId, after, 1000);
          },
          check: () => check,
        },
      );
      const { handle, snapshots } = await watch(null, { ownRuns: rule });
      await settled(20_000);
      expect(snapshots().join('')).to.not.include('MARK');
      isDown = false;
      await settled(5000);
      expect(snapshots().at(-1)).to.include(TITLE);
      isDown = true;
      journals('c-2', ['rec-1']);
      await settled(10_000);
      expect(snapshots().at(-1)).to.include(TITLE);
      handle.close();
      expect(clock.countTimers()).to.equal(0);
    });

    for (const isClosed of [true, false]) {
      it(`a sub-agent's journal can't be read while it is open: nothing new is shown until it is, then ${isClosed ? 'its source is closed: it all goes' : 'all of it'}`, async () => {
        let isDown = false;
        const rule = new OwnRunViews(
          { get: async () => runs[0]! },
          () => async () => verdicts(shown),
          {
            readJournal: async (of, after) => {
              if (of.runId !== 'run-2') return readRun(of.orgId, of.runId, after, 1000);
              if (isDown) throw new Error('down');
              const read = new ActivityJournal('run-2', 'ses-1', 'org-1');
              reads(read, 'c-9', ['rec-9']);
              return read.events.filter((e) => e.seq > after);
            },
            check: () => check,
          },
        );
        const { handle, sent, snapshots } = await watch(null, { ownRuns: rule });
        expect(snapshots().at(-1)).to.include(TITLE);
        isDown = true;
        if (isClosed) closed = ['rec-9'];
        const works = new ActivityJournal('run-1', 'ses-1', 'org-1');
        works.add('child.spawned', { childRunId: 'run-2', invocationId: 't2.0' }, 'node');
        works.add('task.created', { taskId: 't-9', title: 'LATE-title', status: 'pending' });
        events = [...events, ...works.events].map((e, at) => ({ ...e, seq: at + 1 }));
        changed();
        await settled(30_000);
        expect(sent.join('')).to.not.include('LATE');
        isDown = false;
        await settled(35_000);
        expect(sent.join('').includes('LATE-title')).to.equal(!isClosed);
        expect(snapshots().at(-1)!.includes(TITLE)).to.equal(!isClosed);
        handle.close();
        expect(clock.countTimers()).to.equal(0);
      });
    }

    for (const isClosed of [true, false]) {
      it(`a sub-agent's journal can't be read, while an older read of it is still out: nothing new is shown until it is read again, then ${isClosed ? 'its source is closed: it all goes' : 'all of it'}`, async () => {
        let read: 'ok' | 'down' | 'slow' = 'ok';
        const releases: Array<() => void> = [];
        const child = new ActivityJournal('run-2', 'ses-1', 'org-1');
        const rule = new OwnRunViews(
          { get: async () => runs[0]! },
          () => async () => verdicts(shown),
          {
            readJournal: async (of, after) => {
              if (of.runId !== 'run-2') return readRun(of.orgId, of.runId, after, 1000);
              if (read === 'down') throw new Error('down');
              const page = child.events.filter((e) => e.seq > after);
              if (read === 'slow' && releases.length === 0) await new Promise<void>((resolve) => releases.push(resolve));
              return page;
            },
            check: () => check,
          },
        );
        const { handle, sent, snapshots } = await watch(null, { ownRuns: rule });
        const adds = (of: (journal: ActivityJournal) => void) => {
          const more = new ActivityJournal('run-1', 'ses-1', 'org-1');
          of(more);
          events = [...events, ...more.events].map((e, at) => ({ ...e, seq: at + 1 }));
          changed();
        };
        read = 'down';
        adds((of) => of.add('child.spawned', { childRunId: 'run-2', invocationId: 't2.0' }, 'node'));
        await settled(100);
        read = 'slow';
        for (let i = 0; i < 40 && releases.length === 0; i += 1) await settled(500);
        expect(releases, "the clock's read is out").to.have.length(1);
        reads(child, 'c-9', ['rec-9']);
        if (isClosed) closed = ['rec-9'];
        read = 'down';
        adds((of) => of.add('task.created', { taskId: 't-9', title: 'LATE-title', status: 'pending' }));
        await settled(100);
        releases[0]!();
        await settled(30_000);
        expect(sent.join('')).to.not.include('LATE');
        read = 'ok';
        await settled(35_000);
        expect(sent.join('').includes('LATE-title')).to.equal(!isClosed);
        expect(snapshots().at(-1)!.includes(TITLE)).to.equal(!isClosed);
        handle.close();
        expect(clock.countTimers()).to.equal(0);
      });
    }

    it('a card is answered while a journal that could not be read is read again, and nothing known names a source: what comes after it goes', async () => {
      const written = new ActivityJournal('run-1', 'ses-1', 'org-1');
      reads(written, 'c-1', []);
      events = written.events;
      let read: 'ok' | 'down' | 'slow' = 'ok';
      const rule = new OwnRunViews(
        { get: async () => runs[0]! },
        () => async () => verdicts(shown),
        {
          readJournal: async (of, after) => {
            if (of.runId !== 'run-2') return readRun(of.orgId, of.runId, after, 1000);
            if (read === 'down') throw new Error('down');
            if (read === 'slow') {
              // The clock's read alone: the one the card brings is answered before it.
              read = 'ok';
              await new Promise((resolve) => setTimeout(resolve, 1000));
            }
            return [];
          },
          check: () => check,
        },
      );
      const { handle, sent } = await watch(null, { ownRuns: rule });
      const adds = (of: (journal: ActivityJournal) => void) => {
        const more = new ActivityJournal('run-1', 'ses-1', 'org-1');
        of(more);
        events = [...events, ...more.events].map((e, at) => ({ ...e, seq: at + 1 }));
        changed();
      };
      read = 'down';
      adds((of) => of.add('child.spawned', { childRunId: 'run-2', invocationId: 't2.0' }, 'node'));
      await settled(1000);
      read = 'slow';
      await settled(4500);
      adds((of) => {
        of.add('interaction.resolved', { interactionId: 'ix.approve.t1.0', decision: 'denied', by: 'p_user', channel: 'web' }, 'node');
        of.add('task.created', { taskId: 't-9', title: 'LATE-title', status: 'pending' });
      });
      await settled(20_000);
      expect(sent.join('')).to.include('LATE-title');
      expect(asked).to.deep.equal([]);
      handle.close();
      expect(clock.countTimers()).to.equal(0);
    });

    describe('what comes while it is open waits for the check as the words in the chat do', () => {
      /** Watched with a live command, whose output comes by `says`. */
      const withCommand = async () => {
        let live: (frames: unknown[]) => void = () => undefined;
        let n = 0;
        const frame = (kind: string, data: Record<string, unknown>) => ({ runId: 'run-1', fence: 1, modelAttempt: 1, n: (n += 1), kind, data: { commandId: 'cmd-1', ...data } });
        const seen = await watch({
          read: async () => ({ deltas: [], cursor: '' }),
          follow: (_run: string, _cursor: string, on: typeof live) => ((live = on), { close: () => undefined }),
        });
        live([frame('command_started', { command: 'ls' }), frame('command_output', { stream: 'stdout', text: 'EARLY' })]);
        await settled();
        const all = () => seen.sent.join('');
        expect(all(), 'as it comes while all is open').to.include(TITLE).and.to.include('event: output').and.to.include('EARLY');
        return { ...seen, all, says: (text: string) => live([frame('command_output', { stream: 'stdout', text })]) };
      };
      /** A step, a plan item, a command, a file's changes and work handed to a sub-agent. */
      const works = (callId: string, recordIds: string[]) => {
        const later = new ActivityJournal('run-1', 'ses-1', 'org-1');
        reads(later, callId, recordIds);
        later.add('task.created', { taskId: `t-${callId}`, title: `LATE-title-${callId}`, status: 'pending' });
        later.add('x.pipeshub.engine.progress', { kind: 'command', text: 'LATE-cmd', data: { callId: `cmd-${callId}` } });
        later.add('x.pipeshub.engine.progress', { kind: 'diff', text: 'plan.md', data: { change: 'modified', diff: 'LATE-diff' } });
        later.turn(2, [{ callId: `s-${callId}`, name: 'spawn_agent', args: { role: 'reader', goal: 'LATE-goal' } }]);
        later.add('child.spawned', { childRunId: 'run-2', invocationId: 't2.0' }, 'node');
        events = [...events, ...later.events].map((e, at) => ({ ...e, seq: at + 1 }));
        changed();
      };
      const ends = (type: string, status: HarnessRun['status']) => {
        runs = [run('run-1', { status })];
        events = [...events, { ...events[0]!, seq: events.length + 1, type, writer: 'node', data: { outcome: 'answered' } } as never];
        changed();
      };

      for (const isOpen of [false, true]) {
        it(`a new source, ${isOpen ? 'open: all of it goes once the check says so' : 'closed: none of it is ever sent'}`, async () => {
          const { handle, says, all, snapshots } = await withCommand();
          takes = 300;
          if (!isOpen) closed = ['rec-3'];
          works('c-2', ['rec-3']);
          await settled(100);
          says('LATE-output');
          await settled(100);
          expect(all()).to.not.include('LATE').and.to.not.include('c-2');
          await settled(1000);
          if (isOpen) for (const part of ['title', 'cmd', 'diff', 'goal', 'output']) expect(snapshots().at(-1)).to.include(`LATE-${part}`);
          else {
            expect(all()).to.not.include('LATE').and.to.not.include('c-2');
            expect(snapshots().at(-1)).to.include('"status":"running"').and.to.not.include(TITLE).and.to.not.include('EARLY');
          }
          handle.close();
          expect(clock.countTimers()).to.equal(0);
        });
      }

      for (const isClosed of [false, true]) {
        it(`no check answers while a command goes on: nothing is sent, however much it writes; then ${isClosed ? 'a source is closed: it all goes' : 'one copy has the last of it'}`, async () => {
          const { handle, says, all, sent, snapshots } = await withCommand();
          fails = true;
          await settled(5000);
          const before = sent.length;
          for (let i = 0; i < 400; i += 1) says(`LATE-${i} ${'x'.repeat(1000)}`);
          works('c-2', ['rec-3']);
          await settled(60_000);
          expect(sent.slice(before).filter((c) => c.startsWith('event:'))).to.deep.equal([]);
          expect(all()).to.not.include('LATE');
          fails = false;
          if (isClosed) closed = ['rec-3'];
          await settled(35_000);
          const after = sent.slice(before).filter((c) => c.startsWith('event:'));
          expect(after.length).to.be.lessThan(4);
          expect(after.join('').length, 'the panel keeps the end of the output alone').to.be.lessThan(30_000);
          expect(snapshots().at(-1)!.includes('LATE-399')).to.equal(!isClosed);
          if (isClosed) expect(all()).to.not.include('LATE');
          else {
            says('LATE-live');
            await settled();
            expect(sent.at(-1)).to.include('event: output').and.to.include('LATE-live');
          }
          handle.close();
          expect(clock.countTimers()).to.equal(0);
        });
      }

      for (const [type, status] of [['run.completed', 'completed'], ['run.cancelled', 'cancelled']] as const) {
        for (const isShown of [true, false]) {
          it(`${type} while no check answers: it is told at once, as its answer in the chat is ${isShown ? 'shown' : 'hidden'}`, async () => {
            const { handle, says, all, sent, snapshots } = await withCommand();
            fails = true;
            await settled(5000);
            says('LATE-output');
            works('c-2', ['rec-3']);
            await settled(1000);
            expect(all()).to.not.include('LATE');
            shown = isShown ? ['run-1'] : [];
            ends(type, status);
            await settled();
            await handle.done;
            expect(sent.at(-1)).to.include('event: end').and.to.include(status);
            expect(snapshots().at(-1)!.includes('LATE-title')).to.equal(isShown);
            expect(clock.countTimers()).to.equal(0);
          });
        }
      }

      for (const isLost of [true, false]) {
        it(`a card is answered right after a check: ${isLost ? 'nothing after it is shown once a source was closed since' : 'what comes after it goes'}`, async () => {
          const { handle, all } = await withCommand();
          await settled(5000);
          if (isLost) closed = ['rec-1'];
          const later = new ActivityJournal('run-1', 'ses-1', 'org-1');
          later.add('interaction.resolved', { interactionId: 'ix.approve.t1.0', decision: 'denied', by: 'p_user', channel: 'web' }, 'node');
          later.add('task.created', { taskId: 't-9', title: 'LATE-title', status: 'pending' });
          events = [...events, ...later.events].map((e, at) => ({ ...e, seq: at + 1 }));
          changed();
          await settled();
          expect(all().includes('LATE-title')).to.equal(!isLost);
          handle.close();
        });
      }

      it('a run that rests on nothing recorded shows its steps and output at once, and nothing is asked', async () => {
        events = [];
        const written = new ActivityJournal('run-1', 'ses-1', 'org-1');
        reads(written, 'c-1', []);
        events = written.events;
        fails = true;
        const { handle, says, all } = await withCommand();
        works('c-2', []);
        says('LATE-output');
        await settled();
        expect(all()).to.include('LATE-title').and.to.include('LATE-output');
        expect(asked).to.deep.equal([]);
        handle.close();
      });
    });

    it('of a job that goes on after its request ended, or is gone: as that answer shows', async () => {
      const own = events;
      const job = goal('run-1', childOf('root') as Partial<HarnessRun>);
      for (const [root, isShown] of [[run('root'), true], [run('root'), false], [null, false]] as const) {
        events = own;
        shown = isShown ? ['root'] : [];
        runs = root === null ? [job] : [job, root];
        const { handle, snapshots } = await watch();
        expect(snapshots().join('').includes('MARK')).to.equal(isShown);
        handle.close();
      }
    });

    describe('of a job, open while its request goes on and the job says nothing', () => {
      let read: number;
      let failsAt: number;
      const root = (over: Partial<HarnessRun> = {}) => run('root', { status: 'running', sourcesGiven: { recordIds: ['rec-given'], complete: true }, ...over });
      const watched = async () => {
        read = 0;
        failsAt = 0;
        runs = [goal('run-1', childOf('root') as Partial<HarnessRun>), root()];
        const own = new OwnRunViews(
          {
            get: async (_org, runId) => {
              read += 1;
              if (read === failsAt) throw new Error('down');
              return runs.find((r) => r.runId === runId) ?? null;
            },
          },
          () => async () => verdicts(shown),
          { readJournal: (of, after) => readRun(of.orgId, of.runId, after, 1000), check: () => check },
        );
        const seen = await watch(null, { ownRuns: own });
        expect(seen.snapshots().at(-1)).to.include('MARK');
        return seen;
      };

      it('a source the request reads, closed: gone within two intervals', async () => {
        const { handle, snapshots } = await watched();
        closed = ['rec-later'];
        const later = new ActivityJournal('root', 'ses-1', 'org-1');
        reads(later, 'c-9', ['rec-later']);
        events = [...events, ...later.events];
        await settled(10_000);
        expect(snapshots().at(-1)).to.not.include('MARK');
        handle.close();
        expect(clock.countTimers()).to.equal(0);
      });

      for (const isShown of [true, false]) {
        it(`the request ends, its answer ${isShown ? 'shown: it stays, whatever is lost after' : 'hidden: gone within one interval'}`, async () => {
          const { handle, snapshots } = await watched();
          shown = isShown ? ['root'] : [];
          runs = [runs[0]!, root({ status: 'completed' })];
          await settled(5000);
          expect(snapshots().at(-1)!.includes('MARK')).to.equal(isShown);
          closed = ['rec-given'];
          const before = read;
          await settled(20_000);
          expect(snapshots().at(-1)!.includes('MARK')).to.equal(isShown);
          expect(read, 'nothing more to look at').to.equal(before);
          expect(clock.countTimers()).to.equal(1);
          handle.close();
          expect(clock.countTimers()).to.equal(0);
        });
      }

      it('the request is gone, or the read of its verdict fails once: gone too, at the latest at the next look', async () => {
        for (const isGone of [true, false]) {
          const { handle, snapshots } = await watched();
          shown = [];
          runs = isGone ? [runs[0]!] : [runs[0]!, root({ status: 'completed' })];
          if (!isGone) failsAt = read + 2;
          await settled(isGone ? 5000 : 10_000);
          expect(snapshots().at(-1)).to.not.include('MARK');
          handle.close();
        }
      });
    });

    it('a source it reads while it is watched counts too', async () => {
      const { handle, snapshots } = await watch();
      closed = ['rec-3'];
      journals('c-2', ['rec-3']);
      await settled(100);
      expect(snapshots().at(-1)).to.not.include('MARK');
      handle.close();
    });

    for (const isShown of [true, false]) {
      it(`lost while it ran, its end is judged by its answer in the chat: ${isShown ? 'shown' : 'hidden'}`, async () => {
        const { handle, snapshots } = await watch();
        closed = ['rec-1'];
        await settled(5000);
        expect(snapshots().at(-1)).to.not.include('MARK');
        closed = [];
        shown = isShown ? ['run-1'] : [];
        runs = [run('run-1')];
        events = [...events, { ...events[0]!, seq: 200, type: 'run.completed', writer: 'node', data: { outcome: 'answered' } }];
        changed();
        await settled();
        await handle.done;
        expect(snapshots().at(-1)!.includes(TITLE)).to.equal(isShown);
        expect(clock.countTimers()).to.equal(0);
      });
    }
  });
});
