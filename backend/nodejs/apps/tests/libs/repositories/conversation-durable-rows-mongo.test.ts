import { expect } from 'chai';
import mongoose from 'mongoose';
import sinon from 'sinon';
import { appendDurableRows } from '../../../src/libs/repositories/conversation/durable-rows/mongo';
import { transactionWrites } from '../../../src/libs/repositories/agent-harness/transaction-writes/mongo';
import { ConflictError } from '../../../src/libs/repositories/errors';
import type { DurableRows } from '../../../src/libs/repositories/conversation/types';
import type { Tx } from '../../../src/libs/repositories/uow';
import { ChatSession } from '../../../src/modules/enterprise_search/schema/chat.session.schema';

const id = () => new mongoose.Types.ObjectId().toString();

/**
 * Counters a transaction attempt took when it created or bound the session are used without a read, but only for an
 * append whose insert would refuse a stale `seq`. One that stores no rows is checked against the session as it stands.
 */
describe('Mongo durable rows: an empty append in the transaction that bound the session', () => {
  afterEach(() => sinon.restore());

  // The session after this attempt already appended one row: its counter moved past the held one.
  const setUp = () => {
    sinon.stub(transactionWrites, 'owns').returns(true);
    const findOne = sinon.stub(ChatSession, 'findOne').returns({
      select: () => ({
        session: () => ({
          lean: async () => ({
            _id: new mongoose.Types.ObjectId(),
            orgId: new mongoose.Types.ObjectId(),
            nextSeq: 1,
            harnessLedger: { seq: 1, digest: 'd1' },
            rev: 1,
          }),
        }),
      }),
    } as never);
    const update = sinon.stub(transactionWrites, 'update').resolves();
    sinon.stub(transactionWrites, 'insert').resolves();
    const ledgerAfter = sinon.stub().returns({ seq: 0, digest: 'stale' });
    const append = (rows: DurableRows) =>
      appendDurableRows(
        { sessionId: id(), orgId: id() },
        rows,
        { accounted: { lastSeq: 0, ledger: { seq: 0, digest: 'd0' }, rev: 0 }, ledgerAfter, state: { status: 'Complete' } },
        { session: {} } as unknown as Tx,
      );
    return { findOne, update, append };
  };

  it('refuses held counters the session moved past when the append has no rows', async () => {
    const { findOne, update, append } = setUp();
    const outcome = await append([]).then(() => 'written', (error: unknown) => error);
    expect(outcome).to.be.instanceOf(ConflictError);
    expect(findOne.calledOnce).to.equal(true);
    expect(update.called).to.equal(false);
  });

  it('refuses them too when the rows come from a builder that returns none', async () => {
    const { findOne, update, append } = setUp();
    const outcome = await append({ citations: [], build: () => [] }).then(() => 'written', (error: unknown) => error);
    expect(outcome).to.be.instanceOf(ConflictError);
    expect(findOne.calledOnce).to.equal(true);
    expect(update.called).to.equal(false);
  });
});
