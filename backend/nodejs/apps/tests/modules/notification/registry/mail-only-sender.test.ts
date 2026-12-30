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

  it('sends again after another process that held the claim released it', async () => {
    const increment = sinon
      .stub()
      .onFirstCall()
      .resolves(2)
      .onSecondCall()
      .resolves(1);
    const dispatch = sinon.stub().resolves(true);
    const send = createMailOnlySender({
      dispatcher: { dispatch },
      cache: () => ({ increment }) as any,
      resolveRecipients,
    });

    await send(message);
    expect(dispatch.called).to.equal(false);
    await send(message);
    expect(dispatch.calledOnce).to.equal(true);
  });

  it('takes a claim whose release failed before the retry counts it', async () => {
    const del = sinon
      .stub()
      .onFirstCall()
      .rejects(new Error('cache down'))
      .resolves(1);
    const increment = sinon.stub().resolves(1);
    const dispatch = sinon.stub().resolves(true).onFirstCall().resolves(false);
    const send = createMailOnlySender({
      dispatcher: { dispatch },
      cache: () => ({ increment, delete: del }) as any,
      resolveRecipients,
    });

    expect(await send(message)).to.equal(false);
    expect(await send(message)).to.equal(true);
    expect(del.calledTwice).to.equal(true);
    expect(dispatch.calledTwice).to.equal(true);
  });

  it('leaves the shared key alone when it could not take the claim there', async () => {
    const del = sinon.stub().resolves(1);
    const increment = sinon.stub().rejects(new Error('cache down'));
    const send = createMailOnlySender({
      dispatcher: { dispatch: sinon.stub().resolves(false) },
      cache: () => ({ increment, delete: del }) as any,
      resolveRecipients,
    });

    expect(await send(message)).to.equal(false);
    expect(del.called).to.equal(false);
  });
});
