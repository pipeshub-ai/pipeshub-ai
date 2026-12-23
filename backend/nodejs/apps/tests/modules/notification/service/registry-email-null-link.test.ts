import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { RegistryEmailDispatcher } from '../../../../src/modules/notification/service/registry-email.dispatcher';

describe('registry email without a link', () => {
  it('mails a notification whose producer wrote the missing link as null', async () => {
    const publishEvent = sinon.stub().resolves();
    const logger = {
      info: sinon.stub(),
      warn: sinon.stub(),
      error: sinon.stub(),
    };
    const dispatcher = new RegistryEmailDispatcher(
      { publishEvent },
      { findEmail: async () => 'a@x.test' },
      'https://app.test',
      logger as any,
    );

    await dispatcher.dispatch({
      orgId: 'o1',
      assignedTo: 'u1',
      redirectLink: null,
      emailIntent: { template: 'x', title: 'T', message: 'M' },
      notification: { id: '1', type: 'x' },
    } as any);

    expect(logger.error.called).to.equal(false);
    expect(
      publishEvent.firstCall.args[0].payload.mail.templateData,
    ).to.deep.equal({ title: 'T', message: 'M' });
  });
});
