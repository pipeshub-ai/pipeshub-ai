import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { smtpConfigCheck } from '../../../../src/modules/user_management/middlewares/smtpConfigCheck';
import { ConfigurationManagerServiceCommand } from '../../../../src/libs/commands/configuration_manager/cm.service.command';
import { SMTP_NOT_CONFIGURED_MESSAGE } from '../../../../src/modules/mail/utils/smtp-configured';

describe('smtpConfigCheck Middleware', () => {
  let req: any;
  let res: any;
  let next: sinon.SinonStub;
  let executeStub: sinon.SinonStub;
  const cmBackend = 'http://localhost:3004';
  const scopedJwtSecret = 'test-scoped-secret';

  beforeEach(() => {
    req = {
      user: {
        userId: '507f1f77bcf86cd799439011',
        orgId: '507f1f77bcf86cd799439012',
      },
      headers: {
        authorization: 'Bearer test-token',
      },
    };
    res = {
      status: sinon.stub().returnsThis(),
      json: sinon.stub(),
    };
    next = sinon.stub();
  });

  afterEach(() => {
    sinon.restore();
  });

  it('should return a middleware function when called with cmBackend', () => {
    const middleware = smtpConfigCheck(cmBackend, scopedJwtSecret);
    expect(middleware).to.be.a('function');
  });

  it('should call next() when SMTP config is valid', async () => {
    executeStub = sinon.stub(ConfigurationManagerServiceCommand.prototype, 'execute').resolves({
      statusCode: 200,
      data: {
        host: 'smtp.example.com',
        port: 587,
        fromEmail: 'noreply@example.com',
      },
    });

    const middleware = smtpConfigCheck(cmBackend, scopedJwtSecret);
    await middleware(req, res, next);

    expect(next.calledOnce).to.be.true;
    expect(next.firstCall.args).to.have.lengthOf(0);
  });

  it('should call next with InternalServerError when execute returns a malformed response', async () => {
    executeStub = sinon.stub(ConfigurationManagerServiceCommand.prototype, 'execute').resolves(undefined as any);

    const middleware = smtpConfigCheck(cmBackend, scopedJwtSecret);
    await middleware(req, res, next);

    expect(next.calledOnce).to.be.true;
    const error = next.firstCall.args[0];
    expect(error.message).to.contain('PipesHub tried to check the email settings');
  });

  describe('the configuration service answers non-200', () => {
    const answer = async (cm: { statusCode: number; data?: unknown; headers?: Record<string, string> }) => {
      executeStub = sinon.stub(ConfigurationManagerServiceCommand.prototype, 'execute').resolves(cm as any);
      await smtpConfigCheck(cmBackend, scopedJwtSecret)(req, res, next);
      expect(next.calledOnce).to.be.true;
      return next.firstCall.args[0];
    };

    it('a 500 is a 502 in plain words, without the service text', async () => {
      const error = await answer({ statusCode: 500, data: { error: { message: 'Server error' } } });
      expect(error).to.have.property('statusCode', 502);
      expect(error.message).to.contain('PipesHub tried to check the email settings');
      expect(error.message).not.to.contain('Server error');
    });

    it('a 503 stays 503 and keeps its Retry-After', async () => {
      const error = await answer({ statusCode: 503, data: {}, headers: { 'retry-after': '7' } });
      expect(error).to.have.property('statusCode', 503);
      expect(error.metadata).to.include({ retryAfter: '7' });
    });

    // The call carries a token Node minted: a refusal of it is ours, not the caller's session.
    for (const status of [401, 403]) {
      it(`a ${status} to Node's own token is a 502, not the caller's ${status}`, async () => {
        const error = await answer({ statusCode: status, data: { error: { message: 'invalid token' } } });
        expect(error).to.have.property('statusCode', 502);
        expect(error.cause).to.deep.equal({ status });
      });
    }
  });

  describe('email not set up is one 400 with reasonCode smtp_not_configured', () => {
    const cases: Array<[string, unknown]> = [
      ['nothing stored', null],
      ['host missing', { port: 587, fromEmail: 'noreply@example.com' }],
      ['host empty', { host: '', port: 587, fromEmail: 'noreply@example.com' }],
      ['port missing', { host: 'smtp.example.com', fromEmail: 'noreply@example.com' }],
      ['from address missing', { host: 'smtp.example.com', port: 587 }],
    ];
    for (const [name, data] of cases) {
      it(name, async () => {
        executeStub = sinon.stub(ConfigurationManagerServiceCommand.prototype, 'execute').resolves({
          statusCode: 200,
          data,
        });

        await smtpConfigCheck(cmBackend, scopedJwtSecret)(req, res, next);

        const error = next.firstCall.args[0];
        expect(error).to.have.property('statusCode', 400);
        expect(error.metadata).to.include({ reasonCode: 'smtp_not_configured' });
        expect(error.message).to.equal(SMTP_NOT_CONFIGURED_MESSAGE);
      });
    }
  });

  it('should refuse with a 400 when an admin turned email off', async () => {
    executeStub = sinon.stub(ConfigurationManagerServiceCommand.prototype, 'execute').resolves({
      statusCode: 200,
      data: {
        host: 'smtp.example.com',
        port: 587,
        fromEmail: 'noreply@example.com',
        enabled: false,
      },
    });

    const middleware = smtpConfigCheck(cmBackend, scopedJwtSecret);
    await middleware(req, res, next);

    expect(next.calledOnce).to.be.true;
    const error = next.firstCall.args[0];
    expect(error).to.have.property('statusCode', 400);
    expect(error.message).to.contain('Email is turned off');
    expect(error.metadata).to.include({ reasonCode: 'email_turned_off' });
  });

  it('answers 401, not "Account not found", when the request has no user', async () => {
    req.user.userId = undefined;

    const middleware = smtpConfigCheck(cmBackend, scopedJwtSecret);
    await middleware(req, res, next);

    expect(next.calledOnce).to.be.true;
    const error = next.firstCall.args[0];
    expect(error).to.have.property('statusCode', 401);
  });

  it('should handle errors from the command execution', async () => {
    const commandError = new Error('Network error');
    executeStub = sinon.stub(ConfigurationManagerServiceCommand.prototype, 'execute').rejects(commandError);

    const middleware = smtpConfigCheck(cmBackend, scopedJwtSecret);
    await middleware(req, res, next);

    expect(next.calledOnce).to.be.true;
    const error = next.firstCall.args[0];
    expect(error).to.be.an('error');
    expect(error.message).to.equal('Network error');
  });
});
