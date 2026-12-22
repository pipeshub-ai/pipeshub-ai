import { expect } from 'chai';
import sinon from 'sinon';
import * as orgContext from '../../../src/libs/context/orgContext';
import * as configLoader from '../../../src/modules/configuration_manager/config/config';
import { deleteSmtpConfig } from '../../../src/modules/configuration_manager/controller/cm_controller';
import * as configEvents from '../../../src/modules/notification/registry/config-events';

describe('SMTP notice when the mail service cannot reload', () => {
  afterEach(() => sinon.restore());

  it('still tells the admins, since the settings were already removed', async () => {
    sinon
      .stub(configLoader, 'loadConfigurationManagerConfig')
      .returns({ algorithm: 'aes-256-gcm', secretKey: 'a'.repeat(64) } as any);
    const notify = sinon.stub(configEvents, 'notifyConfigChanged').resolves();
    sinon.stub(orgContext, 'getCurrentOrgId').returns('o');
    const kv = { get: sinon.stub().resolves(null), delete: sinon.stub().resolves() } as any;
    const next = sinon.stub();
    const res = { status: sinon.stub().returnsThis(), json: sinon.stub() };

    // Nothing listens on port 1, so the reload fails.
    await deleteSmtpConfig(kv, 'http://127.0.0.1:1', 'scoped-secret')(
      { user: { userId: 'u', orgId: 'o' }, headers: {} } as any,
      res as any,
      next,
    );

    expect(kv.delete.calledOnce).to.equal(true);
    expect(notify.calledOnce).to.equal(true);
    expect(notify.firstCall.args).to.deep.equal([configEvents.CONFIG_SMTP_OFF, 'o', 'u']);
    expect(next.calledOnce).to.equal(true);
    expect(next.firstCall.args[0]).to.be.instanceOf(Error);
    expect(res.status.called).to.equal(false);
  });
});
