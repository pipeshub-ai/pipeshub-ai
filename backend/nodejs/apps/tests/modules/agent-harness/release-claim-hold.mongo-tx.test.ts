import { expect } from 'chai';
import sinon from 'sinon';
import mongoose from 'mongoose';
import { MongoRunAdmissionStore } from '../../../src/libs/repositories/agent-harness/run-admission-store/mongo';
import { AgentRunModel } from '../../../src/libs/repositories/agent-harness/execution/schema/execution.schema';
import { asMongoSession } from '../../../src/libs/repositories/agent-harness/durable-transaction/mongo';
import { durableCommits } from '../../../src/libs/repositories/agent-harness/durable-transaction/commits';

/** A claim-hold release on MongoDB announces only what the transaction attempt that committed enqueued. */
describe('MongoRunAdmissionStore.releaseClaimHold: transaction retries', () => {
  afterEach(() => sinon.restore());

  it("publishes no ready notice an aborted attempt deferred when the retried attempt matched nothing", async () => {
    const session = {
      // The driver retries the whole callback after a transient error: the first attempt's writes were aborted.
      withTransaction: async (attempt: () => Promise<void>) => {
        await attempt();
        await attempt();
      },
      endSession: async () => undefined,
    };
    sinon.stub(mongoose, 'startSession').resolves(session as never);
    // The first attempt released the run; by the retry another Node had released it.
    const updateOne = sinon.stub(AgentRunModel.collection, 'updateOne');
    updateOne.onFirstCall().resolves({ matchedCount: 1 } as never);
    updateOne.onSecondCall().resolves({ matchedCount: 0 } as never);
    const notify = sinon.stub();
    const dispatches = {
      enqueue: async (_records: unknown[], tx: unknown) => durableCommits.defer(asMongoSession(tx as never), notify),
    };
    const store = new MongoRunAdmissionStore({
      dispatches,
      time: { read: async () => 5_000 },
      transactionsAvailable: true,
    } as never);

    const released = await store.releaseClaimHold({
      orgId: 'o1',
      runId: 'run-1',
      revision: 0,
      profile: 'dispatched',
    } as never);

    expect(released).to.equal(false);
    expect(notify.called).to.equal(false);
  });
});
