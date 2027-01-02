import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { AxiosError } from 'axios';
import { Org } from '../../../../src/modules/user_management/schema/org.schema';
import { UserCredentials } from '../../../../src/modules/auth/schema/userCredentials.schema';
import { UserAccountController } from '../../../../src/modules/auth/controller/userAccount.controller';
import { SMTP_PROBLEM_MESSAGES } from '../../../../src/modules/mail/types/mail-event.types';

const settle = () => new Promise((resolve) => setImmediate(resolve));

// What MailService throws when the mail route answers this status.
const mailRouteError = (status: number, message = 'x') =>
  new AxiosError('Error sending mail', 'ERR_BAD_RESPONSE', undefined, undefined, {
    status,
    data: { error: { message } },
  } as any);

describe('UserAccountController: a sign-in mail the mail route could not take', () => {
  const CODE_LOST = "The sign-in code email couldn't be sent";
  const LINK_LOST = "The password reset email couldn't be sent";
  let sendMail: sinon.SinonStub;
  let warn: sinon.SinonStub;
  let getUserByEmail: sinon.SinonStub;
  let controller: UserAccountController;
  let clock: sinon.SinonFakeTimers;

  beforeEach(() => {
    sinon
      .stub(UserAccountController.prototype as unknown as { assertSignInEmailReady: () => Promise<void> }, 'assertSignInEmailReady')
      .resolves();
    sinon.stub(UserCredentials, 'findOne').resolves({ isBlocked: false, save: sinon.stub().resolves() } as any);
    sinon.stub(Org, 'findOne').resolves({ shortName: 'TestOrg' } as any);
    sendMail = sinon.stub();
    warn = sinon.stub();
    getUserByEmail = sinon.stub();
    controller = new UserAccountController(
      { frontendUrl: 'http://frontend:3000', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' } as any,
      { getUserByEmail } as any,
      { sendMail } as any,
      {} as any,
      {} as any,
      { info: sinon.stub(), debug: sinon.stub(), warn, error: sinon.stub() } as any,
      {} as any,
      {} as any,
    );
    clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
  });

  afterEach(() => {
    clock.restore();
    sinon.restore();
  });

  const lost = (message: string) => warn.args.filter(([said]) => said === message);
  const generate = () =>
    controller.generateAndSendLoginOtp('u1', 'o1', 'Test', 'user@example.com', '127.0.0.1');

  it('answers at once, then mails the same code again and logs no lost email', async () => {
    sendMail.onFirstCall().rejects(mailRouteError(503));
    sendMail.onSecondCall().resolves({ statusCode: 200, data: 'sent' });

    expect((await generate()).statusCode).to.equal(200);
    await settle();
    expect(sendMail.callCount).to.equal(1);

    await clock.tickAsync(60_000);

    expect(sendMail.callCount).to.equal(2);
    const [first, second] = sendMail.args.map(([mail]) => mail.templateData.otp);
    expect(second).to.equal(first);
    expect(lost(CODE_LOST)).to.have.length(0);
  });

  it('does not send an older code again once a newer one was mailed', async () => {
    sendMail.onFirstCall().rejects(mailRouteError(503));
    sendMail.onSecondCall().resolves({ statusCode: 200, data: 'sent' });

    await generate();
    await settle();
    await generate();
    await clock.tickAsync(60_000);

    expect(sendMail.callCount).to.equal(2);
    const [older, newer] = sendMail.args.map(([mail]) => mail.templateData.otp);
    expect(newer).to.not.equal(older);
    expect(lost(CODE_LOST)).to.have.length(0);
  });

  it('gives up after three attempts and logs the lost email once', async () => {
    sendMail.callsFake(async () => {
      throw mailRouteError(503);
    });

    await generate();
    await clock.tickAsync(60_000);

    expect(sendMail.callCount).to.equal(3);
    expect(lost(CODE_LOST)).to.have.length(1);
  });

  it('mails the code again when the mail server was not reached', async () => {
    sendMail.onFirstCall().rejects(mailRouteError(502, SMTP_PROBLEM_MESSAGES.unreachable));
    sendMail.onSecondCall().resolves({ statusCode: 200, data: 'sent' });

    await generate();
    await clock.tickAsync(60_000);

    expect(sendMail.callCount).to.equal(2);
    expect(lost(CODE_LOST)).to.have.length(0);
  });

  for (const [what, message] of [
    ['a refused login', SMTP_PROBLEM_MESSAGES.auth],
    ['a refused message', "We couldn't send that email."],
  ] as const) {
    it(`does not send again after the 502 of ${what}`, async () => {
      sendMail.callsFake(async () => {
        throw mailRouteError(502, message);
      });

      await generate();
      await clock.tickAsync(60_000);

      expect(sendMail.callCount).to.equal(1);
      expect(lost(CODE_LOST)).to.have.length(1);
    });
  }

  it('does not send again after a 504, which may still be delivered', async () => {
    sendMail.callsFake(async () => {
      throw mailRouteError(504);
    });

    await generate();
    await clock.tickAsync(60_000);

    expect(sendMail.callCount).to.equal(1);
    expect(lost(CODE_LOST)).to.have.length(1);
  });

  it('mails a password reset link again', async () => {
    getUserByEmail.resolves({
      statusCode: 200,
      data: { _id: 'u1', email: 'user@example.com', orgId: 'o1', fullName: 'Test User' },
    });
    sendMail.onFirstCall().rejects(mailRouteError(503));
    sendMail.onSecondCall().resolves({ statusCode: 200 });
    const res: any = { status: sinon.stub().returnsThis(), send: sinon.stub().returnsThis() };

    await controller.forgotPasswordEmail(
      { body: { email: 'user@example.com' }, ip: '127.0.0.1' } as any,
      res,
      sinon.stub(),
    );
    expect(res.send.calledOnce).to.equal(true);
    await clock.tickAsync(60_000);

    expect(sendMail.callCount).to.equal(2);
    expect(lost(LINK_LOST)).to.have.length(0);
  });
});
