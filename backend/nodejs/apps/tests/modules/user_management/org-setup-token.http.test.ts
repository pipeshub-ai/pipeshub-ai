import 'reflect-metadata';
import http, { Server } from 'node:http';
import { AddressInfo } from 'node:net';
import { expect } from 'chai';
import sinon from 'sinon';
import express from 'express';
import { Container } from 'inversify';
import { OrgController } from '../../../src/modules/user_management/controller/org.controller';
import {
  createOrgRouter,
  ORG_CREATION_ATTEMPTS_PER_MINUTE,
} from '../../../src/modules/user_management/routes/org.routes';
import { SetupTokenService } from '../../../src/modules/user_management/services/setup-token.service';
import { setOrgRepository } from '../../../src/libs/repositories/org';
import { InMemoryKeyValueStore } from '../../../src/libs/keyValueStore/providers/InMemoryKeyValueStore';
import { useRateLimitCache } from '../../../src/libs/middlewares/shared-rate-limit-store';
import { ErrorMiddleware } from '../../../src/libs/middlewares/error.middleware';
import { Logger } from '../../../src/libs/services/logger.service';
import { BadRequestError } from '../../../src/libs/errors/http.errors';

const ADMIN = {
  accountType: 'business',
  registeredName: 'Acme',
  contactEmail: 'admin@acme.test',
  adminFullName: 'Ada Admin',
  password: 'Str0ng-Passw0rd!',
};

describe('POST /api/v1/org with the setup token', () => {
  let server: Server;
  let base: string;
  let orgs: Array<Record<string, unknown>>;
  let logged: string[];
  let responses: string[];
  let setupTokens: SetupTokenService;

  const token = () => logged.join('\n').match(/\b[0-9a-f]{32}\b/)?.[0] ?? '';

  const call = (method: string, path: string, body?: unknown) =>
    new Promise<{ status: number; body: any }>((resolve, reject) => {
      const data = body === undefined ? '' : JSON.stringify(body);
      const req = http.request(
        `${base}${path}`,
        { method, headers: { 'content-type': 'application/json' } },
        (res) => {
          let text = '';
          res.on('data', (chunk: Buffer) => (text += chunk.toString()));
          res.on('end', () => {
            responses.push(text + JSON.stringify(res.headers));
            resolve({ status: res.statusCode ?? 0, body: text ? JSON.parse(text) : null });
          });
        },
      );
      req.on('error', reject);
      req.end(data);
    });
  const create = (extra: Record<string, unknown> = {}) =>
    call('POST', '/api/v1/org', { ...ADMIN, ...extra });

  beforeEach(async () => {
    useRateLimitCache(undefined);
    orgs = [];
    logged = [];
    responses = [];
    setOrgRepository({
      countLive: async () => orgs.length,
      allocateIds: () => ({ orgId: 'o1', adminUserId: 'u1' }),
      // `onlyOrg` is what the stores enforce atomically.
      createWithAdmin: async (input: any) => {
        if (input.onlyOrg && orgs.length > 0)
          throw new BadRequestError('There is already an organization');
        orgs.push(input.org);
        return {
          org: { ...input.org, _id: 'o1' },
          adminUserId: 'u1',
          adminEmail: input.admin.email,
        };
      },
    } as never);

    const kv = new InMemoryKeyValueStore<string>();
    const logger = Logger.getInstance({ service: 'setup-token-test' });
    setupTokens = new SetupTokenService(
      {
        get: (key: string) => kv.getKey(key) as never,
        compareAndSet: (key: string, a: any, b: any) => kv.compareAndSet(key, a, b),
        delete: (key: string) => kv.deleteKey(key),
      },
      { warn: (m: string) => logged.push(m), error: (m: string) => logged.push(m) } as never,
      async () => orgs.length > 0,
      { SECRET_KEY: 'http-test-secret-key-0123456789abcdef' },
      (line: string) => void logged.push(line),
    );
    const container = new Container();
    container.bind('Logger').toConstantValue(logger);
    container.bind('AuthMiddleware').toConstantValue({
      authenticate: (_q: unknown, _s: unknown, next: () => void) => next(),
      scopedTokenValidator: () => (_q: unknown, _s: unknown, next: () => void) => next(),
    });
    container.bind('SetupTokenService').toConstantValue(setupTokens);
    container.bind('OrgController').toConstantValue(
      new OrgController(
        { rsAvailable: 'false' } as never,
        {} as never,
        logger,
        { publishEvent: async () => undefined } as never,
      ),
    );
    await setupTokens.announce();

    const app = express();
    app.use(express.json());
    app.use('/api/v1/org', createOrgRouter(container));
    app.use(ErrorMiddleware.handleError());
    server = await new Promise<Server>((resolve) => {
      const s = app.listen(0, '127.0.0.1', () => resolve(s));
    });
    base = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
  });

  afterEach(async () => {
    setOrgRepository();
    await new Promise((resolve) => server.close(resolve));
  });

  it('refuses a sign-up with no token or a wrong one, and writes nothing', async () => {
    for (const extra of [{}, { setupToken: '' }, { setupToken: 12345 }]) {
      const res = await create(extra);
      expect(res.status).to.equal(403);
      expect(res.body.error.reasonCode).to.equal('setup_token_required');
    }
    const wrong = await create({ setupToken: 'f'.repeat(32) });
    expect(wrong.status).to.equal(403);
    expect(wrong.body.error.reasonCode).to.equal('setup_token_invalid');
    expect(orgs).to.have.length(0);
  });

  it('refuses a wrong token sent to another spelling of the route', async () => {
    for (const path of ['/api/v1/org/', '/api/v1/ORG', '/api/v1/org?setupToken=' + token()]) {
      const res = await call('POST', path, ADMIN);
      expect(res.status, path).to.equal(403);
    }
    expect(orgs).to.have.length(0);
  });

  it('creates the organisation with the right token, without keeping the token in it', async () => {
    const res = await create({ setupToken: token() });

    expect(res.status).to.equal(200);
    expect(orgs).to.have.length(1);
    expect(orgs[0]).to.not.have.property('setupToken');
  });

  it('refuses the token once the organisation exists, even after it is gone again', async () => {
    const used = token();
    await create({ setupToken: used });

    const again = await create({ setupToken: used, contactEmail: 'other@acme.test' });
    expect(again.status).to.equal(400);
    expect(again.body.error.message).to.equal('There is already an organization');

    orgs.length = 0;
    const afterRemoval = await create({ setupToken: used });
    expect(afterRemoval.status).to.equal(403);
    expect(orgs).to.have.length(0);
  });

  it('lets two concurrent valid requests create exactly one organisation', async () => {
    const results = await Promise.all([
      create({ setupToken: token() }),
      create({ setupToken: token(), contactEmail: 'second@acme.test' }),
    ]);

    expect(results.filter((r) => r.status === 200)).to.have.length(1);
    expect(orgs).to.have.length(1);
  });

  it('answers, with the audit written, while the used token is still being removed', async () => {
    setupTokens.retire = () => new Promise<void>(() => undefined);
    const audited = sinon.spy(Logger.prototype, 'info');

    const res = await create({ setupToken: token() });

    expect(res.status).to.equal(200);
    expect(JSON.stringify(audited.args)).to.include('org.create');
    audited.restore();
  });

  it('rate limits guesses', async () => {
    for (let i = 0; i < ORG_CREATION_ATTEMPTS_PER_MINUTE; i += 1) {
      expect((await create({ setupToken: 'f'.repeat(32) })).status).to.equal(403);
    }
    const limited = await create({ setupToken: token() });
    expect(limited.status).to.equal(429);
    expect(orgs).to.have.length(0);
  });

  it('never puts the token in a response', async () => {
    const value = token();
    await call('GET', '/api/v1/org/exists');
    await create();
    await create({ setupToken: 'wrong-token-wrong-token' });
    await create({ setupToken: value, contactEmail: 'not-an-email' });
    await create({ setupToken: value, accountType: 'nope' });
    await create({ setupToken: value });
    await create({ setupToken: value });
    await call('GET', '/api/v1/org/exists');

    expect(value).to.have.length(32);
    expect(responses).to.have.length(8);
    expect(responses.join('\n')).to.not.include(value);
  });
});
