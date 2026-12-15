import { expect } from 'chai';
import type { ClientSession } from 'mongoose';
import sinon from 'sinon';
import { Logger } from '../../../src/libs/services/logger.service';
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
    const warn = sinon.spy(Logger.prototype, 'warn');
    const insert = sinon
      .stub(OutboxEvent, 'insertMany')
      .rejects(new Error('outbox unreachable'));
    await appendChanges([change], undefined);
    await appendChanges([change], null);
    expect(insert.callCount).to.equal(2);
    // The shared failure class, so queries for it find a dropped notification; the exception's own name apart.
    const warned = warn.getCalls().find((c) => c.args[0] === 'conversation_changes.append_skipped');
    expect(warned?.args[1]).to.deep.include({ error_class: 'internal', error_type: 'Error' });
    expect(ERROR_CLASSES).to.include((warned?.args[1] as { error_class: string }).error_class);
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
