import { expect } from 'chai';
import type { ClientSession } from 'mongoose';
import sinon from 'sinon';
import { captureLogRecords, inRequestContext, newRequestId, recordsOf } from '../../helpers/log-capture';
import { ERROR_CLASSES } from '../../../src/libs/utils/error-class';
import { appendChanges } from '../../../src/libs/repositories/conversation/change-rows/mongo';
import { transactionWrites } from '../../../src/libs/repositories/agent-harness/transaction-writes/mongo';
import { OutboxEvent } from '../../../src/libs/repositories/outbox/schema/outbox.schema';

describe('conversation change rows on MongoDB (review of #8109)', () => {
  afterEach(() => sinon.restore());
  const change = {
    orgId: '0000000000000000000000a1',
    sessionId: '0000000000000000000000b1',
    kind: 'messages.rewritten' as const,
    messageIds: ['0000000000000000000000c1'],
  };

  it('without a transaction the write before it is committed: a failed append does not report that write as failed', async () => {
    const records = captureLogRecords();
    const insert = sinon.stub(OutboxEvent, 'insertMany').rejects(new Error('outbox unreachable'));
    // Each append under its own request: each must write its own warning (one append that stops logging fails this).
    const ids = [newRequestId('append'), newRequestId('append')];
    await inRequestContext(ids[0]!, () => appendChanges([change], undefined));
    await inRequestContext(ids[1]!, () => appendChanges([change], null));
    expect(insert.callCount).to.equal(2);
    for (const id of ids) {
      const mine = recordsOf(records, id);
      expect(mine.map((r) => r.message), id).to.deep.equal(['conversation_changes.append_skipped']);
      expect(String(mine[0]!.level), id).to.include('warn');
      // The shared failure class, so queries for it find a dropped notification; the exception's own name apart.
      expect(mine[0], id).to.deep.include({ error_class: 'internal', error_type: 'Error' });
      expect(ERROR_CLASSES).to.include(mine[0]!.error_class);
    }
  });

  it('a change row carries the id of the request that wrote it, so its delivery stays in that chain', async () => {
    const insert = sinon.stub(OutboxEvent, 'insertMany').resolves([] as never);
    const id = newRequestId('append');
    await inRequestContext(id, () => appendChanges([change], undefined));
    const [row] = insert.firstCall.args[0] as unknown as Array<{ headers: Record<string, string> }>;
    expect(row!.headers).to.deep.equal({ eventType: 'conversation.changed', 'x-request-id': id });
  });

  it('in a transaction a failed append fails it, so the write and its row roll back together', async () => {
    sinon
      .stub(transactionWrites, 'insert')
      .rejects(new Error('outbox unreachable'));
    const session = {} as unknown as ClientSession;
    const failed = await appendChanges([change], session).then(
      () => null,
      (e: unknown) => e,
    );
    expect(failed).to.be.instanceOf(Error);
  });
});
