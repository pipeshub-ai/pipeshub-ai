/**
 * Whether a finished run's views still show its actor what it did: they show no more than their chat shows of the
 * answer the run wrote. A child follows its root run, a run still going hides nothing, and what nothing confirms is
 * hidden.
 */
import { expect } from 'chai';
import sinon from 'sinon';
import {
  hiddenRunEvents,
  OwnRunViews,
  type OwnAnswerCheck,
} from '../../../../src/modules/agent-harness/application/own-answers';
import { RunActivityService } from '../../../../src/modules/agent-harness/application/run-activity-service';
import { RunFollowupsService } from '../../../../src/modules/agent-harness/application/run-followups-service';
import { RunListService } from '../../../../src/modules/agent-harness/application/run-lists';
import { LIVE_CHECK_WAIT_MS, RunTimelineService } from '../../../../src/modules/agent-harness/application/run-timeline-service';
import { SharedCitationService } from '../../../../src/modules/agent-harness/application/shared-citations';
import { InMemoryRecordReadAccess } from '../../../../src/modules/agent-harness/adapters/in-memory-record-access';
import { HarnessNotFoundError } from '../../../../src/modules/agent-harness/domain/errors';
import type { HarnessRun } from '../../../../src/modules/agent-harness/domain/execution';
import { silentHarnessLogger } from '../../../../src/modules/agent-harness/application/harness-log';
import { ActivityJournal } from '../support/activity-journal';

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

  it('a run still going hides nothing and is not asked about; nor is anything where no check is bound', async () => {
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
