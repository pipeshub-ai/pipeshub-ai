import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { RegistryEmailDispatcher } from '../../../../src/modules/notification/service/registry-email.dispatcher';
import { EmailTemplateType } from '../../../../src/modules/mail/middlewares/types';
import { getEmailContent } from '../../../../src/modules/mail/utils/email-content';
import { SERVICE_ACCOUNT_EMAIL_DOMAIN } from '../../../../src/modules/user_management/constants/service-account.constants';

const ORG = '64b000000000000000000001';
const USER = '64b000000000000000000002';

const input = (over: Record<string, unknown> = {}) =>
  ({
    orgId: ORG,
    assignedTo: USER,
    dedupeKey: 'report.ready:1',
    redirectLink: '/reports/1',
    emailIntent: {
      template: 'reportReady',
      title: 'Report ready',
      message: 'Your report is ready.',
    },
    notification: { id: 'n1', type: 'report.ready' },
    ...over,
  }) as any;

describe('RegistryEmailDispatcher', () => {
  let publishEvent: sinon.SinonStub;
  let findEmail: sinon.SinonStub;
  let logger: Record<'info' | 'warn' | 'error' | 'debug', sinon.SinonStub>;
  let dispatcher: RegistryEmailDispatcher;

  beforeEach(() => {
    publishEvent = sinon.stub().resolves();
    findEmail = sinon.stub().resolves('bob@example.com');
    logger = {
      info: sinon.stub(),
      warn: sinon.stub(),
      error: sinon.stub(),
      debug: sinon.stub(),
    };
    dispatcher = new RegistryEmailDispatcher(
      { publishEvent },
      { findEmail },
      'https://app.example.com/',
      logger as any,
    );
  });

  it('mails the title and message to the recipient through the generic template', async () => {
    await dispatcher.dispatch(input());
    const { mail } = publishEvent.firstCall.args[0].payload;
    expect(mail.emailTemplateType).to.equal(EmailTemplateType.Notification);
    expect(mail.sendEmailTo).to.deep.equal(['bob@example.com']);
    expect(mail.subject).to.equal('Report ready');
    expect(mail.templateData).to.include({
      title: 'Report ready',
      message: 'Your report is ready.',
      openUrl: 'https://app.example.com/reports/1',
    });
  });

  it('mails an address captured before the account was removed, without looking the account up', async () => {
    await dispatcher.dispatch(
      input({
        emailIntent: {
          template: 'user.removed',
          title: 'Removed',
          message: 'Gone.',
          toEmail: 'gone@example.com',
        },
      }),
    );
    expect(findEmail.called).to.equal(false);
    expect(
      publishEvent.firstCall.args[0].payload.mail.sendEmailTo,
    ).to.deep.equal(['gone@example.com']);
  });

  it('mails nothing to a captured service account address', async () => {
    await dispatcher.dispatch(
      input({
        emailIntent: {
          template: 'user.removed',
          title: 'Removed',
          message: 'Gone.',
          toEmail: `bot@${SERVICE_ACCOUNT_EMAIL_DOMAIN}`,
        },
      }),
    );
    expect(publishEvent.called).to.equal(false);
  });

  it('leaves out the button for a missing or off-site link', async () => {
    await dispatcher.dispatch(input({ redirectLink: undefined }));
    await dispatcher.dispatch(input({ redirectLink: '//evil.example.com' }));
    for (const call of publishEvent.getCalls()) {
      expect(call.args[0].payload.mail.templateData).to.not.have.property(
        'openUrl',
      );
    }
  });

  it('sends nothing without a title and message, or without an address', async () => {
    await dispatcher.dispatch(
      input({ emailIntent: { template: 'reportReady' } }),
    );
    findEmail.resolves(null);
    await dispatcher.dispatch(input());
    expect(publishEvent.called).to.equal(false);
  });

  it('sends only where SMTP is configured, by default', async () => {
    await dispatcher.dispatch(input());
    expect(publishEvent.firstCall.args[0].payload.ifSmtpConfigured).to.equal(
      true,
    );
  });

  it('names no sender unless one is given', async () => {
    await dispatcher.dispatch(input());
    const { mail } = publishEvent.firstCall.args[0].payload;
    expect(mail).to.not.have.property('productName');
    expect(mail).to.not.have.property('fromEmailDomain');
  });

  it('never throws when the mail queue fails', async () => {
    publishEvent.rejects(new Error('down'));
    await dispatcher.dispatch(input());
    expect(logger.error.calledOnce).to.equal(true);
  });
});

describe('the generic notification mail', () => {
  it('shows the title and message, escaped', () => {
    const html = getEmailContent(EmailTemplateType.Notification, {
      title: 'Note <b>added</b>',
      message: 'Hello & welcome',
      name: 'Bob',
      openUrl: 'https://app.example.com/x',
    });
    expect(html).to.include('Note &lt;b&gt;added&lt;/b&gt;');
    expect(html).to.include('Hello &amp; welcome');
    expect(html).to.include('https://app.example.com/x');
  });

  it('has no button without a link', () => {
    const html = getEmailContent(EmailTemplateType.Notification, {
      title: 't',
      message: 'm',
    });
    expect(html).to.not.include('Open in');
  });
});
