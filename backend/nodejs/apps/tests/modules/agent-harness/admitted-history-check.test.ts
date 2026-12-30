import { expect } from 'chai';
import sinon from 'sinon';
import {
  ADMITTED_HISTORY_CHECK_HOLD_MS,
  HELD_RUN_CANCEL_AFTER_MS,
  recheckHeldRuns,
  withAdmittedHistoryCheck,
} from '../../../src/modules/agent-harness/application/admitted-history-check';
import type { RunAdmissionStore } from '../../../src/modules/agent-harness/domain/admission';

/** A run admitted while a record delete ran is checked once committed; a failed check cancels it (fail closed). */
describe('withAdmittedHistoryCheck', () => {
  const run = { orgId: 'o1', runId: 'run-1', revision: 3 };
  const admitted = (over: Record<string, unknown> = {}) => ({ sessionId: 's1', run, created: true, ...over });
  const storeOf = (result: unknown) => {
    const stubs = { admit: sinon.stub().resolves(result), replay: sinon.stub().resolves('kept') };
    // The two calls a test watches; the rest of the store is not reached.
    return Object.assign(stubs as unknown as RunAdmissionStore, { stubs });
  };

  it('checks a new run of a conversation with the time its admission started, after the store committed it', async () => {
    const store = storeOf(admitted());
    const check = sinon.stub().resolves();
    const cancel = sinon.stub().resolves();
    const guarded = withAdmittedHistoryCheck(store, () => check, cancel, () => 1234);

    const result = await guarded.admit({} as never, 1);

    expect(result).to.deep.equal(admitted());
    expect(check.calledOnceWithExactly({ orgId: 'o1', sessionId: 's1', runId: 'run-1', sinceMs: 1234 })).to.equal(true);
    expect(check.calledAfter(store.stubs.admit)).to.equal(true);
    expect(cancel.called).to.equal(false);
    // Everything else is the store's own.
    expect(await (guarded as unknown as { replay(): Promise<string> }).replay()).to.equal('kept');
  });

  it('leaves alone a replayed admission, a steering message, a queued next turn, and a build with no check', async () => {
    for (const result of [admitted({ created: false }), admitted({ queued: { messageSeq: 2 } }), admitted({ nextRun: {} })]) {
      const check = sinon.stub().resolves();
      await withAdmittedHistoryCheck(storeOf(result), () => check, sinon.stub()).admit({} as never, 1);
      expect(check.called).to.equal(false);
    }
    expect(await withAdmittedHistoryCheck(storeOf(admitted()), () => undefined, sinon.stub()).admit({} as never, 1))
      .to.deep.equal(admitted());
  });

  it('cancels the run and fails the admission when the check fails, even when the cancel fails too', async () => {
    for (const cancel of [sinon.stub().resolves(), sinon.stub().rejects(new Error('run store down'))]) {
      const guarded = withAdmittedHistoryCheck(
        storeOf(admitted()),
        () => sinon.stub().rejects(new Error('conversation store down')),
        cancel,
      );
      let failure: unknown;
      try {
        await guarded.admit({} as never, 1);
      } catch (error) {
        failure = error;
      }
      expect((failure as Error).message).to.equal('conversation store down');
      expect(cancel.calledOnceWithExactly(run)).to.equal(true);
    }
  });

  it('holds a new run from every worker until its check passed, never releases a run it did not check, and keeps a failed one held', async () => {
    const held = (result: unknown) => {
      const store = storeOf(result);
      const releaseClaimHold = sinon.stub().resolves(true);
      return { store: Object.assign(store, { releaseClaimHold }), releaseClaimHold };
    };
    const passing = held(admitted());
    const check = sinon.stub().resolves();
    await withAdmittedHistoryCheck(passing.store, () => check, sinon.stub()).admit({ runId: 'run-1' } as never, 1);
    expect(passing.store.stubs.admit.firstCall.args[0]).to.deep.equal({ runId: 'run-1', claimHoldMs: ADMITTED_HISTORY_CHECK_HOLD_MS });
    expect(passing.releaseClaimHold.calledOnceWithExactly(run)).to.equal(true);
    expect(passing.releaseClaimHold.calledAfter(check)).to.equal(true);

    // A steering message or a queued next turn returns another admission's run: its hold is that admission's to release.
    for (const other of [admitted({ queued: { messageSeq: 2 } }), admitted({ nextRun: {} })]) {
      const unchecked = held(other);
      await withAdmittedHistoryCheck(unchecked.store, () => sinon.stub().resolves(), sinon.stub()).admit({} as never, 1);
      expect(unchecked.releaseClaimHold.called).to.equal(false);
    }

    const failing = held(admitted());
    const cancel = sinon.stub().resolves();
    await withAdmittedHistoryCheck(failing.store, () => sinon.stub().rejects(new Error('down')), cancel)
      .admit({} as never, 1)
      .catch(() => undefined);
    expect(failing.releaseClaimHold.called).to.equal(false);
    expect(cancel.calledOnce).to.equal(true);

    const replayed = held(admitted({ created: false }));
    await withAdmittedHistoryCheck(replayed.store, () => sinon.stub().resolves(), sinon.stub()).admit({} as never, 1);
    expect(replayed.releaseClaimHold.called, 'a replay admitted nothing new to hold').to.equal(false);
  });
});

/** The sweep of runs whose admitting Node never released their hold. */
describe('recheckHeldRuns', () => {
  const heldRun = (runId: string, createdAt = 0) => ({ orgId: 'o1', sessionId: 's1', runId, revision: 0, createdAt }) as never;

  it('releases nothing while no check is bound (start-up): the holds wait for a later sweep', async () => {
    const releaseClaimHold = sinon.stub().resolves(true);
    const heldRuns = sinon.stub().resolves([heldRun('run-1')]);
    expect(await recheckHeldRuns(heldRuns, { releaseClaimHold }, undefined, sinon.stub(), 10)).to.equal(0);
    expect(releaseClaimHold.called).to.equal(false);
  });

  it('tries every held run when one release fails, then reports the failure', async () => {
    const releaseClaimHold = sinon.stub();
    releaseClaimHold.onFirstCall().rejects(new Error('run store down'));
    releaseClaimHold.resolves(true);
    const heldRuns = sinon.stub().resolves([heldRun('run-1'), heldRun('run-2'), heldRun('run-3')]);
    const failure = await recheckHeldRuns(heldRuns, { releaseClaimHold }, sinon.stub().resolves(), sinon.stub(), 10).then(
      () => null,
      (error: unknown) => error,
    );
    expect((failure as Error).message).to.equal('run store down');
    expect(releaseClaimHold.args.map(([r]) => (r as { runId: string }).runId)).to.deep.equal(['run-1', 'run-2', 'run-3']);
  });

  it('keeps a run held while its check fails, until no redaction its admitting Node runs can still be running; then cancels it', async () => {
    const releaseClaimHold = sinon.stub().resolves(true);
    const cancel = sinon.stub().resolves();
    const failing = sinon.stub().rejects(new Error('conversation store down'));
    const heldRuns = sinon.stub().resolves([heldRun('run-1', 1_000)]);
    expect(await recheckHeldRuns(heldRuns, { releaseClaimHold }, failing, cancel, 10, () => 1_000 + HELD_RUN_CANCEL_AFTER_MS - 1)).to.equal(0);
    expect(cancel.called).to.equal(false);
    expect(await recheckHeldRuns(heldRuns, { releaseClaimHold }, failing, cancel, 10, () => 1_000 + HELD_RUN_CANCEL_AFTER_MS)).to.equal(1);
    expect(cancel.calledOnce).to.equal(true);
    expect(releaseClaimHold.called).to.equal(false);
  });
});
