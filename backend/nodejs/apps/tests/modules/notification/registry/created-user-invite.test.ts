import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import * as orgRepository from '../../../../src/libs/repositories/org';
import { UserController } from '../../../../src/modules/user_management/controller/users.controller';
import { MailService } from '../../../../src/modules/user_management/services/mail.service';

const USER = { _id: '64b000000000000000000001', email: 'new@acme.test' };

function fakeController(passwordAuth: { statusCode: number; data?: unknown }) {
  const sendMail = sinon.stub().resolves({ statusCode: 200, data: {} });
  const self: any = {
    authService: { passwordMethodEnabled: sinon.stub().resolves(passwordAuth) },
    config: { scopedJwtSecret: 'secret', frontendUrl: 'https://app.test' },
    logger: { warn: sinon.stub(), error: sinon.stub() },
    mailService: { sendMail },
  };
  self.sendInviteMail = (UserController.prototype as any).sendInviteMail.bind(
    self,
  );
  const invite = (user: typeof USER) =>
    (UserController.prototype as any).inviteCreatedUser.call(
      self,
      { user: { fullName: 'Ada' } },
      user,
      'org1',
    );
  return { sendMail, invite, self };
}

describe('a user created through POST /users gets the invite mail (S10)', () => {
  beforeEach(() => {
    sinon.stub(orgRepository, 'getOrgRepository').returns({
      getLive: sinon
        .stub()
        .resolves({ registeredName: 'Acme Inc', shortName: 'Acme' }),
    } as any);
  });
  afterEach(() => sinon.restore());

  it('queues the invite, skipped quietly where the org has no SMTP', async () => {
    const { sendMail, invite } = fakeController({
      statusCode: 200,
      data: { isPasswordAuthEnabled: true },
    });
    await invite(USER);
    expect(sendMail.calledOnce).to.equal(true);
    const mail = sendMail.firstCall.args[0];
    expect(mail).to.deep.include({
      emailTemplateType: 'appuserInvite',
      usersMails: [USER.email],
      deliverAsync: true,
      ifSmtpConfigured: true,
    });
    expect(mail.passwordResetLinkFor).to.deep.equal({
      userId: USER._id,
      orgId: 'org1',
      email: USER.email,
    });
  });

  it('sends a sign-in link when the org has no password sign-in', async () => {
    const { sendMail, invite } = fakeController({
      statusCode: 200,
      data: { isPasswordAuthEnabled: false },
    });
    await invite(USER);
    expect(sendMail.firstCall.args[0].templateData.link).to.equal(
      'https://app.test/sign-in',
    );
  });

  it('sends nothing to a demo account or when the sign-in method is unknown', async () => {
    const demo = fakeController({
      statusCode: 200,
      data: { isPasswordAuthEnabled: true },
    });
    await demo.invite({ ...USER, email: 'sam@acme-demo.example' });
    expect(demo.sendMail.called).to.equal(false);
    const unknown = fakeController({ statusCode: 500 });
    await unknown.invite(USER);
    expect(unknown.sendMail.called).to.equal(false);
  });

  it('sends nothing when the invite kind is switched off', async () => {
    const { sendMail, invite } = fakeController({
      statusCode: 200,
      data: { isPasswordAuthEnabled: true },
    });
    process.env.NOTIFICATION_EVENTS_DISABLED = 'user.invited';
    try {
      await invite(USER);
    } finally {
      delete process.env.NOTIFICATION_EVENTS_DISABLED;
    }
    expect(sendMail.called).to.equal(false);
  });

  it('never throws when the lookup fails', async () => {
    const { invite, self } = fakeController({ statusCode: 200 });
    self.authService.passwordMethodEnabled.rejects(new Error('down'));
    await invite(USER);
    expect(self.logger.warn.calledOnce).to.equal(true);
  });

  it('puts the SMTP condition on the queued mail', async () => {
    const publishEvent = sinon.stub().resolves();
    const service = new MailService(
      {} as any,
      { warn() {}, error() {}, info() {}, debug() {} } as any,
      { publishEvent } as any,
    );
    await service.sendMail({
      emailTemplateType: 't',
      initiator: { jwtAuthToken: 'x', orgId: 'org1' },
      usersMails: ['a@b.c'],
      subject: 's',
      deliverAsync: true,
      ifSmtpConfigured: true,
    });
    expect(publishEvent.firstCall.args[0].payload.ifSmtpConfigured).to.equal(
      true,
    );
    await service.sendMail({
      emailTemplateType: 't',
      initiator: { jwtAuthToken: 'x', orgId: 'org1' },
      usersMails: ['a@b.c'],
      subject: 's',
      deliverAsync: true,
    });
    expect(publishEvent.secondCall.args[0].payload).to.not.have.property(
      'ifSmtpConfigured',
    );
  });
});
