/**
 * QA for APPROVAL-DEADLINE (adversarial): the edges of the sweeper's approval expiry that the contract cases do not
 * cover. In-memory store; the same predicate backs mongo and pg (`approvalWaitExpired`).
 */
import { expect } from 'chai';
import { InteractionService } from '../../../src/modules/agent-harness/application/interaction-service';
import {
  APPROVAL_EXPIRY_GRACE_MS,
  APPROVAL_WAIT_ENV,
  DEFAULT_APPROVAL_WAIT_HOURS,
  HarnessRun,
  WAIT_FOR_PERSON_ENV,
} from '../../../src/modules/agent-harness/domain/execution';
import { HARNESS_ENABLED } from './support/rollout';
import { workerEvent } from './support/journal-fixtures';
import {
  ContractHarness,
  START,
  contractClock,
  createContractHarness,
  freshContractBackend,
} from './support/execution-store-contract/harness';
import { inMemoryBackend } from './support/in-memory-backend';

const MINUTE = 60_000;
const HOUR = 60 * MINUTE;
const ASKED_AT = START + 10 * MINUTE;
const EXPIRES_AT = ASKED_AT + DEFAULT_APPROVAL_WAIT_HOURS * HOUR;

describe('APPROVAL-DEADLINE QA (adversarial)', () => {
  let h: ContractHarness;
  const saved: Record<string, string | undefined> = {};
  beforeEach(async () => {
    const clock = contractClock();
    h = createContractHarness(
      await freshContractBackend((c) => inMemoryBackend(c), clock),
      clock,
    );
    h.setRollout({ ...HARNESS_ENABLED, harnessMajor: 2 as const });
    for (const name of [APPROVAL_WAIT_ENV, WAIT_FOR_PERSON_ENV]) {
      saved[name] = process.env[name];
      delete process.env[name];
    }
  });
  afterEach(() => {
    for (const [name, value] of Object.entries(saved)) {
      if (value === undefined) delete process.env[name];
      else process.env[name] = value;
    }
  });

  /** A chat run whose worker opens `asks` (id, kind) and suspends for an approval, as the native driver does. */
  const waiting = async (
    asks: readonly (readonly [string, string])[],
  ): Promise<HarnessRun> => {
    const admitted = await h.admit({
      agentKey: 'agent-1',
      authorization: 'Bearer user',
      deadlineMs: HOUR,
    });
    const run = await h.claim(admitted.run, 'worker-a', 20 * MINUTE);
    h.setNow(ASKED_AT);
    const base = {
      orgId: run.orgId,
      runId: run.runId,
      workerId: 'worker-a',
      attemptId: 'attempt-worker-a',
      fence: run.fence,
      legacyEvents: [],
      outbox: [],
    };
    await h.service.commit({
      ...base,
      commandId: 'worker-a:ask',
      events: asks.map(([interactionId, kind]) =>
        workerEvent('interaction.requested', {
          interactionId,
          kind,
          bindingDigest: `sha256:${'1'.repeat(64)}`,
        }),
      ),
    });
    const suspended = (
      await h.service.commit({
        ...base,
        commandId: 'worker-a:suspend',
        events: [],
        transition: {
          status: 'waiting_approval',
          detail: {
            kind: 'suspend',
            reason: 'approval',
            interactionId: asks[0][0],
          },
        },
      })
    ).run;
    expect(suspended.status).to.equal('waiting_approval');
    return suspended;
  };
  const resolved = async (run: HarnessRun) =>
    (await h.backend.journal.readRun(run.orgId, run.runId, 0, 200))
      .filter((event) => event.type === 'interaction.resolved')
      .map((event) => [
        event.data?.['interactionId'],
        event.data?.['decision'],
      ]);
  const get = async (run: HarnessRun) =>
    (await h.service.get(run.orgId, run.runId)) as HarnessRun;

  it('QA-AD-1: two sweepers racing at the deadline expire the approval once, and neither fails the run', async () => {
    const run = await waiting([['ix.approve.t2.0', 'approval']]);
    h.setNow(EXPIRES_AT);
    const counts = await Promise.all([
      h.service.sweep(10),
      h.service.sweep(10),
    ]);
    expect(counts.reduce((a, b) => a + b, 0)).to.be.within(1, 2);
    expect((await get(run)).status).to.equal('queued');
    expect(await resolved(run)).to.deep.equal([['ix.approve.t2.0', 'expired']]);
    expect(await h.service.sweep(10)).to.equal(0);
  });

  it('QA-AD-5: an expiry that uses up the bound leaves the store sweep for the next tick', async () => {
    const overdue = await h.claim(
      (
        await h.admit({
          agentKey: 'agent-1',
          authorization: 'Bearer user',
          deadlineMs: HOUR,
        })
      ).run,
      'worker-b',
      20 * MINUTE,
    );
    const run = await waiting([['ix.approve.t2.0', 'approval']]);
    h.setNow(EXPIRES_AT);
    expect(await h.service.sweep(1)).to.equal(1);
    expect((await get(run)).status).to.equal('queued');
    expect((await get(overdue)).status).to.equal('running');
  });

  it('QA-AD-6: a wait that comes due after the expiry listed nothing is left to the next pass, not failed', async () => {
    const run = await waiting([['ix.approve.t2.0', 'approval']]);
    const store = h.backend.executionStore;
    const list = store.approvalWaitsDue.bind(store);
    // The expiry's listing reads just before the deadline; the store's sweep reads just after it.
    store.approvalWaitsDue = async () => [];
    h.setNow(EXPIRES_AT);
    await h.service.sweep(10);
    expect((await get(run)).status).to.equal('waiting_approval');
    store.approvalWaitsDue = list;
    await h.service.sweep(10);
    expect((await get(run)).status).to.equal('queued');
    expect(await resolved(run)).to.deep.equal([['ix.approve.t2.0', 'expired']]);
  });

  it('QA-AD-7: an expiry that never succeeds leaves the run to the ordinary deadline failure after the grace', async () => {
    const run = await waiting([['ix.approve.t2.0', 'approval']]);
    h.backend.executionStore.approvalWaitsDue = async () => [];
    h.setNow(EXPIRES_AT + APPROVAL_EXPIRY_GRACE_MS);
    await h.service.sweep(10);
    expect((await get(run)).status).to.equal('failed');
  });

  it('QA-AD-2: a person decides between the sweeper listing the run and expiring it: the decision stands, nothing fails', async () => {
    const run = await waiting([['ix.approve.t2.0', 'approval']]);
    const store = h.backend.executionStore;
    const list = store.approvalWaitsDue.bind(store);
    // The listing is taken a moment before the deadline passes for the person; they approve right after it.
    store.approvalWaitsDue = async (limit: number) => {
      const due = await list(limit);
      h.setNow(EXPIRES_AT - 1);
      await new InteractionService(h.service).resolve({
        orgId: run.orgId,
        runId: run.runId,
        interactionId: 'ix.approve.t2.0',
        decision: 'approved',
        channel: 'web',
        by: 'p_actor',
        commandId: 'decide-at-the-wire',
      });
      h.setNow(EXPIRES_AT);
      return due;
    };
    h.setNow(EXPIRES_AT);
    await h.service.sweep(10);
    const after = await get(run);
    expect(after.status).to.equal('queued');
    expect(await resolved(run)).to.deep.equal([
      ['ix.approve.t2.0', 'approved'],
    ]);
  });

  it('QA-AD-3: a run cancelled while it waits is never resumed by the expiry', async () => {
    const run = await waiting([['ix.approve.t2.0', 'approval']]);
    h.setNow(ASKED_AT + HOUR);
    await h.service.control({
      commandId: 'cancel',
      dispatchCommandId: 'cancel:dispatch',
      orgId: run.orgId,
      runId: run.runId,
      expectedRevision: run.revision,
      action: 'cancel',
    });
    h.setNow(EXPIRES_AT);
    await h.service.sweep(10);
    expect((await get(run)).status).to.equal('cancelled');
    expect(
      (await resolved(run)).filter(([, decision]) => decision === 'expired'),
    ).to.deep.equal([]);
  });

  // The native driver suspends with reason "approval" for every person wait it opens: a connect (the owner signs in
  // to an account, G-12) and an operator's verdict on an effect whose outcome is unknown (P2.9), besides approvals.
  // Only an approval may expire: an unknown outcome expired folds as "rejected", so the model reads a call that may
  // have run as refused and can call it again.
  for (const [label, asks] of [
    [
      'an operator verdict on an unknown outcome',
      [['ix.unknown.t2.0', 'approval']],
    ],
    ['a connect', [['ix.connect.t2.0', 'connect']]],
  ] as const) {
    it(`QA-AD-4: ${label} is not an approval and does not expire at the approval wait`, async () => {
      const run = await waiting(asks);
      h.setNow(EXPIRES_AT);
      await h.service.sweep(10);
      expect(await resolved(run)).to.deep.equal([]);
      expect((await get(run)).status).to.equal('waiting_approval');
    });
  }
});
