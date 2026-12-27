/**
 * What a client gets when email cannot be sent: "email is not set up" is one 400 with
 * `reasonCode: smtp_not_configured` on every route that sends mail, and a failure keeps the status
 * it names (the configuration service's, the SMTP server's, the mail service's) instead of a 500.
 * Each row goes through the real ErrorMiddleware.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import express, { NextFunction, Request, RequestHandler, Response } from 'express';
import { once } from 'events';
import type { AddressInfo } from 'net';
import sinon from 'sinon';
import { ErrorMiddleware } from '../../../src/libs/middlewares/error.middleware';
import { ConfigurationManagerServiceCommand } from '../../../src/libs/commands/configuration_manager/cm.service.command';
import { smtpConfigCheck } from '../../../src/modules/user_management/middlewares/smtpConfigCheck';
import { smtpConfigChecker } from '../../../src/modules/mail/middlewares/checkSmtpConfig';
import { MailController } from '../../../src/modules/mail/controller/mail.controller';
import { MailSenderService } from '../../../src/modules/mail/services/mail.sender.service';
import { SMTP_NOT_CONFIGURED_MESSAGE } from '../../../src/modules/mail/utils/smtp-configured';
import { mailFailureError } from '../../../src/modules/user_management/services/mail.service';

const USER = { userId: '507f1f77bcf86cd799439011', orgId: '507f1f77bcf86cd799439012' };
const SMTP = { host: 'smtp.test', port: 587, fromEmail: 'noreply@acme.test' };
const AUTH_PROBLEM =
  "The email wasn't sent because the mail (SMTP) server rejected the username or password. An admin can update them in Workspace settings > Mail.";

interface Answer {
  status: number;
  body: { error?: { code?: string; message?: string; reasonCode?: string } };
  headers: Headers;
}

/** POST /t runs `handler` as `user`; whatever it passes to next reaches the real ErrorMiddleware. */
async function serve(handler: RequestHandler, user: unknown = USER, body: unknown = {}): Promise<Answer> {
  sinon.stub(ErrorMiddleware as unknown as { logger: unknown }, 'logger').value({
    error: sinon.stub(),
    warn: sinon.stub(),
    info: sinon.stub(),
    debug: sinon.stub(),
  });
  const app = express();
  app.use(express.json());
  app.post('/t', (req: Request, res: Response, next: NextFunction) => {
    (req as Request & { user?: unknown }).user = user;
    Promise.resolve(handler(req, res, next)).catch(next);
  });
  app.use(ErrorMiddleware.handleError());
  const server = app.listen(0, '127.0.0.1');
  await once(server, 'listening');
  try {
    const { port } = server.address() as AddressInfo;
    const res = await fetch(`http://127.0.0.1:${port}/t`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(body),
    });
    const text = await res.text();
    return { status: res.status, body: text ? JSON.parse(text) : {}, headers: res.headers };
  } finally {
    server.close();
  }
}

// The `next` a middleware gets: an error goes to the ErrorMiddleware, a pass answers 200.
const thenPass = (res: Response, next: NextFunction) => (err?: unknown) =>
  err ? next(err) : res.json({ passed: true });

const viaInviteCheck = (
  cm: { statusCode: number; data?: unknown; headers?: Record<string, string> },
  user: unknown = USER,
) => {
  sinon.stub(ConfigurationManagerServiceCommand.prototype, 'execute').resolves(cm as never);
  const check = smtpConfigCheck('http://cm.test', 'scoped-secret');
  return serve(
    (req, res, next) => check(req as never, res, thenPass(res, next)),
    user,
  );
};

const viaMailRouteCheck = (smtp: unknown) =>
  serve((req, res, next) => {
    (req as unknown as { container: unknown }).container = { get: () => ({ getSmtpConfig: async () => smtp }) };
    return smtpConfigChecker(req as never, res, thenPass(res, next));
  });

const viaMailController = (sender: Partial<MailSenderService>) => {
  const controller = new MailController({} as never, {} as never, sender as MailSenderService);
  return serve((req, res, next) => controller.sendMail(req, res, next), USER, { emailTemplateType: 'loginWithOTP' });
};

const answerFor = (error: unknown) =>
  serve(() => {
    throw error;
  });

const expectNotSetUp = (res: Answer) => {
  expect(res.status, JSON.stringify(res.body)).to.equal(400);
  expect(res.body.error?.reasonCode).to.equal('smtp_not_configured');
  expect(res.body.error?.message).to.equal(SMTP_NOT_CONFIGURED_MESSAGE);
};

describe('mail and SMTP failures keep an honest status', () => {
  afterEach(() => sinon.restore());

  describe('email not set up: one 400 with reasonCode smtp_not_configured on every path', () => {
    it('invite routes: a field missing', async () => {
      expectNotSetUp(await viaInviteCheck({ statusCode: 200, data: { port: 587, fromEmail: 'a@b.test' } }));
    });

    it('invite routes: nothing stored', async () => {
      expectNotSetUp(await viaInviteCheck({ statusCode: 200, data: null }));
    });

    it('the mail route check', async () => {
      expectNotSetUp(await viaMailRouteCheck(null));
    });

    it('the mail controller, when the settings went away after the check', async () => {
      expectNotSetUp(await viaMailController({ getSmtpConfig: async () => null }));
    });

    it('email turned off by an admin stays 400, with its own words and code', async () => {
      const res = await viaInviteCheck({ statusCode: 200, data: { ...SMTP, enabled: false } });
      expect(res.status).to.equal(400);
      expect(res.body.error?.message).to.contain('Email is turned off');
      expect(res.body.error?.reasonCode).to.equal('email_turned_off');
    });

    it('SMTP set up passes', async () => {
      expect((await viaInviteCheck({ statusCode: 200, data: SMTP })).status).to.equal(200);
      sinon.restore();
      expect((await viaMailRouteCheck(SMTP)).status).to.equal(200);
    });
  });

  describe('the configuration service failing is relayed, not a 500', () => {
    it('a 503 answers 503 with its Retry-After', async () => {
      const res = await viaInviteCheck({
        statusCode: 503,
        data: { error: { message: 'etcd down' } },
        headers: { 'retry-after': '5' },
      });
      expect(res.status, JSON.stringify(res.body)).to.equal(503);
      expect(res.headers.get('retry-after')).to.equal('5');
      expect(res.body.error?.message).not.to.contain('etcd');
    });

    it('a 500 answers 502', async () => {
      expect((await viaInviteCheck({ statusCode: 500, data: {} })).status).to.equal(502);
    });

    it("a 401 to Node's own scoped token answers 502, not 401 (the browser would refresh a session that is fine)", async () => {
      const res = await viaInviteCheck({ statusCode: 401, data: { error: { message: 'jwt expired' } } });
      expect(res.status).to.equal(502);
      expect(res.body.error?.message).to.contain('check the email settings');
    });
  });

  it('a request with no user is 401, not 404 "Account not found"', async () => {
    expect((await viaInviteCheck({ statusCode: 200, data: SMTP }, null)).status).to.equal(401);
  });

  describe('the direct send route answers by what the SMTP server did', () => {
    const failing = (result: Record<string, unknown>) =>
      viaMailController({ getSmtpConfig: async () => SMTP as never, send: async () => result as never });

    it('the send deadline passed: 504', async () => {
      expect((await failing({ status: 'indeterminate', error: 'deadline', errorClass: 'timeout' })).status).to.equal(504);
    });

    it('a temporary refusal or lost connection: 503', async () => {
      expect((await failing({ status: 'transient', error: '421', errorClass: 'unavailable' })).status).to.equal(503);
    });

    it('a refused message or a server error: 502', async () => {
      expect((await failing({ status: 'permanent', error: '550', errorClass: 'bad_request' })).status).to.equal(502);
      expect((await failing({ status: 'permanent', error: '554', errorClass: 'upstream_5xx' })).status).to.equal(502);
    });

    it('wrong SMTP login stays 502 with the admin sentence', async () => {
      const res = await failing({ status: 'permanent', problem: 'auth', error: '535', errorClass: 'misconfigured' });
      expect(res.status).to.equal(502);
      expect(res.body.error?.message).to.equal(AUTH_PROBLEM);
    });

    it('our own failure (an unknown template) stays 500', async () => {
      expect((await failing({ status: 'permanent', error: 'unknown template', errorClass: 'internal' })).status).to.equal(500);
    });
  });

  describe('user management keeps the mail service status', () => {
    for (const status of [502, 503, 504]) {
      it(`${status} stays ${status}, in plain words`, async () => {
        const res = await answerFor(mailFailureError({ statusCode: status, data: 'smtp.internal:25 refused' }, 'send the invitation'));
        expect(res.status).to.equal(status);
        expect(res.body.error?.message).to.contain('send the invitation');
        expect(res.body.error?.message).not.to.contain('smtp.internal');
      });
    }

    it('a reader-written SMTP sentence keeps its words', async () => {
      const res = await answerFor(mailFailureError({ statusCode: 502, data: AUTH_PROBLEM }, 'send the invitation'));
      expect(res.status).to.equal(502);
      expect(res.body.error?.message).to.equal(AUTH_PROBLEM);
    });

    it('anything else (no answer, a 4xx) stays our 500', async () => {
      expect((await answerFor(mailFailureError({ statusCode: 500, data: 'x' }, 'send the invitation'))).status).to.equal(500);
      expect((await answerFor(mailFailureError({ statusCode: 400, data: 'x' }, 'send the invitation'))).status).to.equal(500);
    });
  });
});
