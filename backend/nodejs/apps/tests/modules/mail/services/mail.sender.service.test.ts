import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import nodemailer from 'nodemailer';
import {
  MailSenderService,
  SmtpSettingsUnreadableError,
} from '../../../../src/modules/mail/services/mail.sender.service';
import { MailModel } from '../../../../src/modules/mail/schema/mailInfo.schema';
import { setMailLogRepository } from '../../../../src/libs/repositories/mail-log';
import { setIdentityPort } from '../../../../src/libs/repositories/identity';
import { getCurrentOrgId } from '../../../../src/libs/context/orgContext';
import { envGuard } from '../../../helpers/env-guard';

describe('MailSenderService', () => {
  let mockLogger: any;
  let sendMailStub: sinon.SinonStub;

  const smtp = {
    host: 'mailpit',
    port: 1025,
    fromEmail: 'no-reply@example.com',
  } as any;

  const body = {
    emailTemplateType: 'appuserInvite',
    subject: 'Invite',
    sendEmailTo: ['user@example.com'],
    templateData: { invitee: 'Admin', orgName: 'Corp', link: 'http://x/y' },
  } as any;

  beforeEach(() => {
    mockLogger = {
      debug: sinon.stub(),
      info: sinon.stub(),
      error: sinon.stub(),
      warn: sinon.stub(),
    };
    sendMailStub = sinon.stub().resolves({ messageId: 'm1' });
    sinon.stub(nodemailer, 'createTransport').returns({
      sendMail: sendMailStub,
      close: sinon.stub(),
    } as any);
    sinon.stub(MailModel.prototype, 'save').resolves({} as any);
  });

  afterEach(() => {
    setMailLogRepository();
    setIdentityPort();
    delete process.env.DOC_STORE;
    sinon.restore();
  });

  it('reads SMTP config through the provider so a rebind is picked up', async () => {
    // AppConfig is rebound on an SMTP update; a captured config would go stale.
    let current: any = { smtp: { host: 'old-host', port: 25, fromEmail: 'a@b.c' } };
    const sender = new MailSenderService(() => current, mockLogger);

    expect((await sender.getSmtpConfig())?.host).to.equal('old-host');

    current = { smtp: { host: 'new-host', port: 587, fromEmail: 'a@b.c' } };
    expect((await sender.getSmtpConfig())?.host).to.equal('new-host');
  });

  it('returns null when SMTP has not been configured', () => {
    const sender = new MailSenderService(() => ({}) as any, mockLogger);
    expect(sender.getSmtpConfig()).to.equal(null);
  });

  it('reports sent on a successful delivery', async () => {
    const sender = new MailSenderService(() => ({ smtp }) as any, mockLogger);
    const result = await sender.send(body, smtp);

    expect(result.status).to.equal('sent');
    expect(sendMailStub.calledOnce).to.be.true;
  });

  it('passes Reply-To through to the transport, and leaves it unset when none is given', async () => {
    const sender = new MailSenderService(() => ({ smtp }) as any, mockLogger);
    await sender.send({ ...body, replyTo: 'person@example.com' }, smtp);
    await sender.send(body, smtp);

    expect(sendMailStub.firstCall.args[0].replyTo).to.equal('person@example.com');
    expect(sendMailStub.secondCall.args[0].replyTo).to.equal(undefined);
  });

  it('still reports sent when only the audit record fails to save', async () => {
    // Otherwise the consumer would retry an email that was already delivered.
    (MailModel.prototype.save as sinon.SinonStub).rejects(new Error('mongo down'));
    const sender = new MailSenderService(() => ({ smtp }) as any, mockLogger);

    const result = await sender.send(body, smtp);
    await new Promise((resolve) => setImmediate(resolve));

    expect(result.status).to.equal('sent');
    expect(mockLogger.error.called).to.be.true;
  });

  it('reports sent without waiting for the audit record to save', async () => {
    // A hung Mongo would otherwise hold the broker handler past its budget.
    (MailModel.prototype.save as sinon.SinonStub).returns(new Promise(() => {}));
    const sender = new MailSenderService(() => ({ smtp }) as any, mockLogger);

    const result = await sender.send(body, smtp);

    expect(result.status).to.equal('sent');
    expect((MailModel.prototype.save as sinon.SinonStub).calledOnce).to.be.true;
  });

  it('sends nothing when the stored SMTP settings were turned off or deleted on another replica', async () => {
    // This process still holds the settings it loaded; only the stored copy says email is off.
    const readStored = sinon.stub().resolves(null);
    const sender = new MailSenderService(() => ({ smtp }) as any, mockLogger, readStored);

    const result = await sender.send(body, smtp);

    expect(result.status).to.equal('permanent');
    expect(readStored.calledOnce).to.be.true;
    expect(sendMailStub.called).to.be.false;
  });

  it('sends nothing, and asks for a retry, when the stored SMTP settings cannot be read', async () => {
    const readStored = sinon.stub().rejects(new Error('kv down'));
    const sender = new MailSenderService(() => ({ smtp }) as any, mockLogger, readStored);

    const result = await sender.send(body, smtp);

    expect(result.status).to.equal('transient');
    expect(sendMailStub.called).to.be.false;
  });

  it('delivers with the stored SMTP settings, not the copy the caller passed', async () => {
    // Another replica saved a new host; this one still passes the settings it loaded.
    const stored = { ...smtp, host: 'smtp.new.example.com' };
    const createTransport = nodemailer.createTransport as sinon.SinonStub;
    const sender = new MailSenderService(
      () => ({ smtp }) as any,
      mockLogger,
      sinon.stub().resolves(stored),
    );

    expect((await sender.send(body, smtp)).status).to.equal('sent');
    expect(createTransport.firstCall.args[0]).to.include({ host: 'smtp.new.example.com' });
  });

  it('resolves the stored SMTP settings, so a replica that loaded none sees email turned on', async () => {
    const sender = new MailSenderService(
      () => ({ smtp: null }) as any,
      mockLogger,
      sinon.stub().resolves(smtp),
    );

    expect(await sender.getSmtpConfig()).to.deep.equal(smtp);
  });

  it('says the store could not be read, rather than that nothing is configured, when there is no loaded copy', async () => {
    const sender = new MailSenderService(
      () => ({ smtp: null }) as any,
      mockLogger,
      sinon.stub().rejects(new Error('kv down')),
    );

    let thrown: unknown;
    try {
      await sender.getSmtpConfig();
    } catch (error) {
      thrown = error;
    }
    expect(thrown).to.be.instanceOf(SmtpSettingsUnreadableError);
  });

  it('falls back to the loaded SMTP settings when the store cannot be read', async () => {
    const sender = new MailSenderService(
      () => ({ smtp }) as any,
      mockLogger,
      sinon.stub().rejects(new Error('kv down')),
    );

    expect(await sender.getSmtpConfig()).to.deep.equal(smtp);
  });

  it('sends when the stored SMTP settings are on', async () => {
    const readStored = sinon.stub().resolves(smtp);
    const sender = new MailSenderService(() => ({ smtp }) as any, mockLogger, readStored);

    expect((await sender.send(body, smtp)).status).to.equal('sent');
    expect(sendMailStub.calledOnce).to.be.true;
  });

  it('classifies an SMTP 5xx rejection as permanent', async () => {
    sendMailStub.rejects(Object.assign(new Error('550 rejected'), {
      responseCode: 550,
    }));
    const sender = new MailSenderService(() => ({ smtp }) as any, mockLogger);

    expect((await sender.send(body, smtp)).status).to.equal('permanent');
  });

  it('classifies a connection timeout as transient', async () => {
    sendMailStub.rejects(Object.assign(new Error('timed out'), {
      code: 'ETIMEDOUT',
    }));
    const sender = new MailSenderService(() => ({ smtp }) as any, mockLogger);

    expect((await sender.send(body, smtp)).status).to.equal('transient');
  });

  it('names a rejected SMTP sign-in so the admin can fix the credentials', async () => {
    sendMailStub.rejects(Object.assign(new Error('Invalid login: 535 Authentication Credentials Invalid'), {
      code: 'EAUTH',
      responseCode: 535,
    }));
    const sender = new MailSenderService(() => ({ smtp }) as any, mockLogger);

    expect(await sender.send(body, smtp)).to.include({ status: 'permanent', problem: 'auth' });
  });

  it('names an unreachable SMTP server only when the message cannot have left', async () => {
    // A fresh sender each time, so earlier connection failures cannot open the circuit.
    const problemFor = async (error: Error) => {
      const sender = new MailSenderService(() => ({ smtp }) as any, mockLogger);
      sendMailStub.rejects(error);
      return ((await sender.send(body, smtp)) as { problem?: string }).problem;
    };

    expect(await problemFor(Object.assign(new Error('connect ECONNREFUSED'), { code: 'ESOCKET', originalCode: 'ECONNREFUSED' }))).to.equal('unreachable');
    expect(await problemFor(Object.assign(new Error('Connection timeout'), { code: 'ETIMEDOUT', timeoutType: 'CONNECT_TIMEOUT' }))).to.equal('unreachable');
    expect(await problemFor(Object.assign(new Error('getaddrinfo ENOTFOUND'), { code: 'EDNS' }))).to.equal('unreachable');
    // These can follow a server that already accepted the message.
    expect(await problemFor(Object.assign(new Error('Timeout'), { code: 'ETIMEDOUT', timeoutType: 'SOCKET_TIMEOUT' }))).to.equal(undefined);
    expect(await problemFor(Object.assign(new Error('Connection closed unexpectedly'), { code: 'ECONNECTION' }))).to.equal(undefined);
    expect(await problemFor(Object.assign(new Error('read ECONNRESET'), { code: 'ESOCKET', originalCode: 'ECONNRESET' }))).to.equal(undefined);
    expect(await problemFor(Object.assign(new Error('550 mailbox unavailable'), { responseCode: 550 }))).to.equal(undefined);
  });

  it('treats an unknown template as permanent rather than retrying it', async () => {
    const sender = new MailSenderService(() => ({ smtp }) as any, mockLogger);
    const result = await sender.send(
      { ...body, emailTemplateType: 'nope' },
      smtp,
    );

    expect(result.status).to.equal('permanent');
    expect(sendMailStub.called).to.be.false;
  });

  it('reuses one pooled transporter with every SMTP stage bounded', async () => {
    const sender = new MailSenderService(() => ({ smtp }) as any, mockLogger);
    await sender.send(body, smtp);
    await sender.send(body, smtp);

    const createTransport = nodemailer.createTransport as sinon.SinonStub;
    // Reused: 1000 invites must not mean 1000 connections and handshakes.
    expect(createTransport.calledOnce).to.be.true;

    const opts = createTransport.firstCall.args[0];
    expect(opts.pool, 'pool').to.be.true;
    expect(opts.dnsTimeout, 'dnsTimeout').to.equal(30_000);
    expect(opts.connectionTimeout, 'connectionTimeout').to.equal(30_000);
    expect(opts.greetingTimeout, 'greetingTimeout').to.equal(30_000);
    expect(opts.socketTimeout, 'socketTimeout').to.equal(60_000);
    // No username configured, so no credentials are offered at all.
    expect(opts.auth, 'auth').to.equal(undefined);
  });

  it('stops using a connection that may be unencrypted once that is no longer allowed', async () => {
    const sender = new MailSenderService(() => ({ smtp }) as any, mockLogger);
    await sender.send(body, { ...smtp, allowUnencrypted: true });
    await sender.send(body, { ...smtp, allowUnencrypted: false });

    const createTransport = nodemailer.createTransport as sinon.SinonStub;
    expect(createTransport.args.map(([opts]) => opts.requireTLS)).to.deep.equal([false, true]);
  });

  describe('settings saved before the choice existed', () => {
    const env = envGuard();
    beforeEach(() => env.snapshot());
    afterEach(() => env.restore());

    for (const [profile, hardened, consequence] of [
      ['requires TLS when hardened', true, 'nothing is sent if the server does not offer STARTTLS'],
      ['sends as it did then on the compatibility profile', false, 'it is sent unencrypted if the server does not offer STARTTLS'],
    ] as const) {
      it(`${profile}, and warns once per start`, async () => {
        process.env.PIPESHUB_HARDENED = String(hardened);
        const sender = new MailSenderService(() => ({ smtp }) as any, mockLogger);

        await sender.send(body, { ...smtp, port: 587 });
        await sender.send(body, { ...smtp, port: 25 });

        const createTransport = nodemailer.createTransport as sinon.SinonStub;
        expect(createTransport.args.map(([opts]) => opts.requireTLS)).to.deep.equal([hardened, hardened]);
        const reminders = mockLogger.warn.args
          .map(([message]: [string]) => message)
          .filter((message: string) => message.includes('do not say whether mail must be encrypted'));
        expect(reminders).to.have.lengthOf(1);
        expect(reminders[0]).to.include(consequence);
      });
    }
  });

  it('does not warn when the choice was made, or on port 465', async () => {
    for (const settings of [
      { ...smtp, allowUnencrypted: true },
      { ...smtp, allowUnencrypted: false },
      { ...smtp, port: 465 },
    ]) {
      await new MailSenderService(() => ({ smtp }) as any, mockLogger).send(body, settings);
    }
    expect(mockLogger.warn.called).to.equal(false);
  });

  it('never lets an attachment read a local file or fetch a URL', async () => {
    const sender = new MailSenderService(() => ({ smtp }) as any, mockLogger);
    await sender.send(
      { ...body, attachments: [{ filename: 'x', path: '/etc/passwd' }] },
      smtp,
    );

    const opts = (nodemailer.createTransport as sinon.SinonStub).firstCall.args[0];
    expect(opts.disableFileAccess, 'disableFileAccess').to.be.true;
    expect(opts.disableUrlAccess, 'disableUrlAccess').to.be.true;
  });

  it('abandons a stalled send at the deadline without dropping the pool', async () => {
    const clock = sinon.useFakeTimers();
    const closeStub = sinon.stub();
    try {
      (nodemailer.createTransport as sinon.SinonStub).returns({
        sendMail: sinon.stub().returns(new Promise(() => {})),
        close: closeStub,
      } as any);
      const sender = new MailSenderService(() => ({ smtp }) as any, mockLogger);

      const promise = sender.send(body, smtp);
      await clock.tickAsync(120_000 + 1);
      const result = await promise;

      expect(result.status).to.equal('indeterminate');
      expect(String((result as { error?: string }).error)).to.contain('deadline');
      // Concurrent sends share this pool, so it must survive one timeout.
      expect(closeStub.called).to.be.false;
    } finally {
      clock.restore();
    }
  });

  it('records the org on the audit entry', async () => {
    let savedOrgId: unknown;
    (MailModel.prototype.save as sinon.SinonStub).callsFake(function (this: any) {
      savedOrgId = this.orgId?.toString();
      return Promise.resolve(this);
    });
    const sender = new MailSenderService(() => ({ smtp }) as any, mockLogger);

    await sender.send({ ...body, orgId: '507f1f77bcf86cd799439012' }, smtp);

    expect(savedOrgId).to.equal('507f1f77bcf86cd799439012');
  });

  it('writes the audit entry in the org named on the mail when the caller bound none', async () => {
    // The route is reached with a service token only, so nothing is bound when the audit write runs.
    let boundDuringRecord: string | undefined;
    const written = new Promise<void>((resolve) =>
      setMailLogRepository({
        record: async () => {
          boundDuringRecord = getCurrentOrgId();
          resolve();
        },
      } as any),
    );
    const sender = new MailSenderService(() => ({ smtp }) as any, mockLogger);

    await sender.send({ ...body, orgId: '507f1f77bcf86cd799439012' }, smtp);
    await written;

    expect(boundDuringRecord).to.equal('507f1f77bcf86cd799439012');
  });

  it('writes the audit entry in the install organisation when the mail names none (PostgreSQL)', async () => {
    // A sign-in code is sent before any user is known, so there is neither a bound org nor one on the mail.
    process.env.DOC_STORE = 'postgres';
    setIdentityPort({ oldestOrgId: async () => 'org-1' } as any);
    let boundDuringRecord: string | undefined;
    const written = new Promise<void>((resolve) =>
      setMailLogRepository({
        record: async () => {
          boundDuringRecord = getCurrentOrgId();
          resolve();
        },
      } as any),
    );
    const sender = new MailSenderService(() => ({ smtp }) as any, mockLogger);

    await sender.send(body, smtp);
    await written;

    expect(boundDuringRecord).to.equal('org-1');
  });

  it('fails fast after repeated connection failures, then probes again after the cooldown', async () => {
    const clock = sinon.useFakeTimers();
    try {
      sendMailStub.rejects(Object.assign(new Error('connect ECONNREFUSED'), {
        code: 'ECONNECTION',
      }));
      const sender = new MailSenderService(() => ({ smtp }) as any, mockLogger);

      for (let i = 0; i < 5; i++) {
        expect((await sender.send(body, smtp)).status).to.equal('transient');
      }
      const tripped = await sender.send(body, smtp);
      expect(tripped.status).to.equal('unavailable');
      expect(sendMailStub.callCount).to.equal(5);

      await clock.tickAsync(60_000 + 1);
      sendMailStub.resolves({ messageId: 'm2' });
      expect((await sender.send(body, smtp)).status).to.equal('sent');
      expect(sendMailStub.callCount).to.equal(6);
    } finally {
      clock.restore();
    }
  });

  it('does not trip the circuit on per-message rejections', async () => {
    sendMailStub.rejects(Object.assign(new Error('550 rejected'), {
      responseCode: 550,
    }));
    const sender = new MailSenderService(() => ({ smtp }) as any, mockLogger);

    for (let i = 0; i < 10; i++) {
      await sender.send(body, smtp);
    }

    expect(sendMailStub.callCount).to.equal(10);
  });

  it('resets the failure streak when the server answers with a rejection', async () => {
    const sender = new MailSenderService(() => ({ smtp }) as any, mockLogger);
    const conn = Object.assign(new Error('down'), { code: 'ECONNECTION' });
    const rejected = Object.assign(new Error('550'), { responseCode: 550 });

    sendMailStub.rejects(conn);
    for (let i = 0; i < 4; i++) await sender.send(body, smtp);
    sendMailStub.rejects(rejected);
    await sender.send(body, smtp);
    sendMailStub.rejects(conn);

    expect((await sender.send(body, smtp)).status).to.equal('transient');
  });

  it('lets the old pool finish in-flight sends before closing it on an SMTP change', async () => {
    let finishOldSend!: () => void;
    const oldClose = sinon.stub();
    const createTransport = nodemailer.createTransport as sinon.SinonStub;
    createTransport.onFirstCall().returns({
      sendMail: sinon.stub().returns(
        new Promise((resolve) => {
          finishOldSend = () => resolve({ messageId: 'old' });
        }),
      ),
      close: oldClose,
    } as any);
    const sender = new MailSenderService(() => ({ smtp }) as any, mockLogger);

    const inFlight = sender.send(body, smtp);
    await sender.send(body, { ...smtp, host: 'new-host' });

    // Closing now would abort the old send mid-DATA and invite a duplicate retry.
    expect(oldClose.called).to.be.false;

    finishOldSend();
    expect((await inFlight).status).to.equal('sent');
    expect(oldClose.calledOnce).to.be.true;
  });
});
