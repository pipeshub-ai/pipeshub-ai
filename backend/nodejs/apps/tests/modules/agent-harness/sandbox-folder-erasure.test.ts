/**
 * SF-1 to SF-3 (E1, from the stage-1 E2E): an engine session's
 * folders on the broker's data volume are erased with the session, through
 * the broker's authenticated `/v1/erase-session`; a broker that cannot be
 * asked fails the step (it is retried) until its attempts run out, then the
 * failure is recorded and the rest of the session is erased. A session whose
 * runs all say that no engine ran has no folder, so its broker is not asked.
 */
import { expect } from 'chai';
import sinon from 'sinon';
import { HttpSandboxReaper } from '../../../src/modules/agent-harness/adapters/http/http-sandbox-reaper';
import { InMemoryErasureJobStore } from '../../../src/modules/agent-harness/adapters/in-memory-session-erasure';
import { SessionErasureRunner } from '../../../src/modules/agent-harness/application/session-erasure';
import { createErasureSteps } from '../../../src/modules/agent-harness/application/session-erasure-steps';
import {
  ERASURE_STEPS,
  ErasureJob,
  failedErasureSteps,
  finishedErasureStatus,
  SANDBOX_FOLDER_ERASE_ATTEMPTS,
} from '../../../src/modules/agent-harness/domain/session-erasure';
import { SessionDataEraser } from '../../../src/modules/agent-harness/ports/session-erasure';

const job: ErasureJob = {
  orgId: 'org-1',
  sessionId: 'ses-1',
  reason: 'user_delete',
  by: 'p_owner',
  status: 'pending',
  step: 'sandbox_folders',
  counts: {},
  attempt: 1,
  failures: 0,
  requestedAt: 0,
  nextAttemptAt: 0,
  completedAt: null,
  lastErrorType: null,
};

type Runs = Array<{ requires?: { features: string[] } }>;
const ENGINE_RUN: Runs = [{ requires: { features: ['executor_engine'] } }];

const stepWith = (sandboxFolders: unknown, logger?: unknown, runs: Runs = ENGINE_RUN) => {
  const stub = {} as never;
  return createErasureSteps({
    ...(logger !== undefined ? { logger: logger as never } : {}),
    runs: { runsOf: () => Promise.resolve(runs) } as never,
    executions: stub,
    workspaceKeys: stub,
    liveBus: null,
    sandboxFolders: sandboxFolders as never,
    artifacts: stub,
    stores: stub,
    conversations: stub,
    journal: stub,
  }).find((eraser) => eraser.step === 'sandbox_folders')!;
};

const noContext = { completeIn: () => Promise.resolve(true) };

describe('E1: sandbox folders are erased with their session', () => {
  it('SF-1: the step asks the broker for the job’s org and session and counts what went', async () => {
    const eraseSession = sinon.stub().resolves(1);
    const outcome = await stepWith({ eraseSession }).erase(job, noContext);
    expect(outcome).to.deep.equal({ kind: 'done', counts: { sandboxFolders: 1 } });
    expect(eraseSession.firstCall.args).to.deep.equal(['org-1', 'ses-1']);
  });

  it('SF-1: no broker in the deployment: nothing to erase', async () => {
    expect(await stepWith(null).erase(job, noContext)).to.deep.equal({ kind: 'done', counts: {} });
  });

  it('SF-3: a session no engine ran in has no folder: a broker that does not answer keeps nothing waiting', async () => {
    for (const runs of [[], [{ requires: { features: ['agent_code', 'chat'] } }]] as Runs[]) {
      const eraseSession = sinon.stub().rejects(new TypeError('fetch failed'));
      expect(await stepWith({ eraseSession }, undefined, runs).erase(job, noContext)).to.deep.equal({ kind: 'done', counts: {} });
      expect(eraseSession.called).to.equal(false);
    }
  });

  it('SF-3: one engine run among others, or a run that does not say what it needed: the broker is asked', async () => {
    for (const other of [ENGINE_RUN[0]!, {}]) {
      const eraseSession = sinon.stub().rejects(new TypeError('fetch failed'));
      let thrown: unknown;
      try {
        await stepWith({ eraseSession }, undefined, [{ requires: { features: ['chat'] } }, other]).erase(job, noContext);
      } catch (error) {
        thrown = error;
      }
      expect(thrown).to.be.instanceOf(TypeError);
    }
  });

  it('SF-1: a broker that cannot be asked fails the step, so the runner retries it', async () => {
    const eraseSession = sinon.stub().rejects(new Error('sandbox broker refused the erasure: HTTP 503'));
    let failed = false;
    try {
      await stepWith({ eraseSession }).erase(job, noContext);
    } catch {
      failed = true;
    }
    expect(failed).to.equal(true);
  });

  it('SF-2: the HTTP eraser posts org and session with the worker credential', async () => {
    const fetchImpl = sinon.stub().resolves(new Response(JSON.stringify({ erased: 1 }), { status: 200 }));
    const eraser = new HttpSandboxReaper(
      async () => 'http://sandbox-broker:8095/',
      async () => 'worker-cred',
      fetchImpl as unknown as typeof fetch,
    );
    expect(await eraser.eraseSession('org-1', 'ses-1')).to.equal(1);
    const [url, init] = fetchImpl.firstCall.args as [string, RequestInit];
    expect(url).to.equal('http://sandbox-broker:8095/v1/erase-session');
    expect((init.headers as Record<string, string>)['Authorization']).to.equal('Bearer worker-cred');
    expect(JSON.parse(init.body as string)).to.deep.equal({ orgId: 'org-1', sessionId: 'ses-1' });
  });

  it('SF-2: no broker configured erases nothing; a refusal or a malformed answer rejects', async () => {
    const none = new HttpSandboxReaper(async () => null, async () => 'worker-cred', sinon.stub() as never);
    expect(await none.eraseSession('org-1', 'ses-1')).to.equal(0);
    for (const response of [
      new Response('{}', { status: 401 }),
      new Response(JSON.stringify({ erased: 'x' }), { status: 200 }),
    ]) {
      const eraser = new HttpSandboxReaper(
        async () => 'http://sandbox-broker:8095',
        async () => 'worker-cred',
        sinon.stub().resolves(response) as unknown as typeof fetch,
      );
      let rejected = false;
      try {
        await eraser.eraseSession('org-1', 'ses-1');
      } catch {
        rejected = true;
      }
      expect(rejected).to.equal(true);
    }
  });

  it('a broker that keeps failing is retried a bounded number of times, then recorded as failed', async () => {
    const eraseSession = sinon.stub().rejects(new TypeError('fetch failed'));
    const logger = { debug: sinon.stub(), info: sinon.stub(), warn: sinon.stub(), error: sinon.stub() };
    const step = stepWith({ eraseSession }, logger);
    for (let failures = 0; failures < SANDBOX_FOLDER_ERASE_ATTEMPTS - 1; failures += 1) {
      let thrown: unknown;
      try {
        await step.erase({ ...job, failures }, noContext);
      } catch (error) {
        thrown = error;
      }
      expect(thrown, `attempt ${String(failures + 1)} is retried`).to.be.instanceOf(TypeError);
    }
    expect(logger.error.called).to.equal(false);
    const last = await step.erase({ ...job, failures: SANDBOX_FOLDER_ERASE_ATTEMPTS - 1 }, noContext);
    expect(last).to.deep.equal({ kind: 'done', counts: { sandboxFolders: 0, sandboxFoldersFailed: 1 } });
    expect(logger.error.firstCall.args[0]).to.equal('session_erasure.sandbox_folders_failed');
    expect(logger.error.firstCall.args[1]).to.deep.include({
      orgId: 'org-1',
      sessionId: 'ses-1',
      attempts: SANDBOX_FOLDER_ERASE_ATTEMPTS,
      errorType: 'TypeError',
    });
  });

  it('with a named broker that does not run, the job still completes and erases its conversation', async () => {
    let now = 1_000;
    const jobs = new InMemoryErasureJobStore(() => now);
    const conversationsErased: string[] = [];
    const unreachable = new HttpSandboxReaper(
      async () => 'http://sandbox-broker:8095',
      async () => 'worker-cred',
      (async () => {
        throw new TypeError('fetch failed');
      }) as unknown as typeof fetch,
    );
    const folders = stepWith(unreachable);
    const erasers: SessionDataEraser<unknown>[] = ERASURE_STEPS.map((name) =>
      name === 'sandbox_folders'
        ? folders
        : {
            step: name,
            erase: async (j: ErasureJob) => {
              if (name === 'conversation') conversationsErased.push(j.sessionId);
              return { kind: 'done' as const };
            },
          },
    );
    const runnerLogs = { error: sinon.stub(), warn: sinon.stub(), info: sinon.stub(), debug: sinon.stub() };
    const runner = new SessionErasureRunner({
      jobs,
      erasers,
      conversations: { state: async () => 'deleted' as const },
      logger: runnerLogs as never,
    });
    await jobs.enqueue({ orgId: 'org-1', sessionId: 'ses-1', reason: 'user_delete', by: 'p_owner' });
    const results: string[] = [];
    for (let round = 0; round < 20; round += 1) {
      const claimed = await jobs.claimDue('h1', 60_000);
      if (claimed === null) break;
      results.push(await runner.run(claimed));
      now = (await jobs.find('org-1', 'ses-1'))!.nextAttemptAt;
    }
    expect(results).to.deep.equal([
      ...Array.from({ length: SANDBOX_FOLDER_ERASE_ATTEMPTS - 1 }, () => 'retry'),
      'completed',
    ]);
    const done = (await jobs.find('org-1', 'ses-1'))!;
    expect(done).to.include({ status: 'completed_with_failures', step: null });
    expect(done.counts).to.include({ sandboxFolders: 0, sandboxFoldersFailed: 1 });
    expect(conversationsErased).to.deep.equal(['ses-1']);
    const audit = runnerLogs.error.getCalls().filter((c) => c.args[0] === 'session_erasure.completed_with_failures');
    expect(audit).to.have.length(1);
    expect(audit[0]!.args[1]).to.deep.include({ orgId: 'org-1', sessionId: 'ses-1', failedSteps: 'sandbox_folders' });
    expect(runnerLogs.info.getCalls().map((c) => c.args[0])).to.not.include('session_erasure.completed');
  });

  it('a step that gave up never ends plain completed; every step done (an absent volume counts 0, no failure) does', async () => {
    const finish = async (stepCounts: Record<string, number>) => {
      const jobs = new InMemoryErasureJobStore(() => 1_000);
      await jobs.enqueue({ orgId: 'org-1', sessionId: 'ses-1', reason: 'user_delete', by: 'p_owner' });
      let current = (await jobs.claimDue('h1', 60_000))!;
      for (const step of ERASURE_STEPS) {
        const next = ERASURE_STEPS[ERASURE_STEPS.indexOf(step) + 1] ?? null;
        expect(await jobs.advance(current, step === 'sandbox_folders' ? stepCounts : {}, next, 60_000)).to.equal(true);
        current = (await jobs.find('org-1', 'ses-1'))!;
      }
      return (await jobs.find('org-1', 'ses-1'))!.status;
    };
    expect(await finish({ sandboxFolders: 0 })).to.equal('completed');
    expect(await finish({ sandboxFolders: 0, sandboxFoldersFailed: 1 })).to.equal('completed_with_failures');
    expect(failedErasureSteps({ sandboxFoldersFailed: 1, conversations: 1 })).to.deep.equal(['sandbox_folders']);
    expect(failedErasureSteps({ sandboxFolders: 0 })).to.deep.equal([]);
    expect(finishedErasureStatus({})).to.equal('completed');
  });
});
