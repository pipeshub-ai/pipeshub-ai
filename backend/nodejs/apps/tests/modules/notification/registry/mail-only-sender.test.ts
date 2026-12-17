import { expect } from 'chai';
import sinon from 'sinon';
import type { ICacheService } from '../../../../src/libs/services/cache/cacheService.interface';
import { createMailOnlySender } from '../../../../src/modules/notification/registry/mail-only-sender';

const message = {
  type: 't',
  orgId: 'o',
  recipientUserIds: ['u'],
  dedupeKey: 'k',
  emailIntent: {},
};
const resolveRecipients = (async () => ['u']) as any;

describe('mail-only sender', () => {
  it('mails once when the shared cache goes away or comes back between two sends', async () => {
    let shared: ICacheService | undefined = {
      increment: sinon.stub().resolves(1),
    } as any;
    const dispatch = sinon.stub().resolves(true);
    const send = createMailOnlySender({
      dispatcher: { dispatch },
      cache: () => shared,
      resolveRecipients,
    });

    await send(message);
    shared = undefined;
    await send(message);

    expect(dispatch.calledOnce).to.equal(true);
  });

  it('reports a mail the queue refused and lets the next send try again', async () => {
    const dispatch = sinon.stub().resolves(true).onFirstCall().resolves(false);
    const send = createMailOnlySender({
      dispatcher: { dispatch },
      resolveRecipients,
    });

    expect(await send(message)).to.equal(false);
    expect(await send(message)).to.equal(true);
    expect(dispatch.calledTwice).to.equal(true);
  });
});
