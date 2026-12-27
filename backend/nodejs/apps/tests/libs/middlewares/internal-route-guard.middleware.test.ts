import 'reflect-metadata';
import { expect } from 'chai';
import express, { RequestHandler } from 'express';
import http from 'http';
import { Container } from 'inversify';
import { AddressInfo } from 'net';
import sinon from 'sinon';
import { createUserRouter } from '../../../src/modules/user_management/routes/users.routes';
import {
  createInternalRouteGuard,
  parseTrustedCidrs,
  resolveInternalRouteMode,
} from '../../../src/libs/middlewares/internal-route-guard.middleware';

function run(
  mode: 'log' | 'deny',
  path: string,
  opts: { ip?: string; headers?: Record<string, string>; cidrs?: string } = {},
) {
  const logger = { warn: sinon.stub(), info: sinon.stub() };
  const req: any = {
    baseUrl: '',
    path,
    headers: opts.headers ?? {},
    socket: { remoteAddress: opts.ip ?? '8.8.8.8' },
  };
  const res: any = {
    statusCode: 0,
    body: undefined,
    status(c: number) {
      this.statusCode = c;
      return this;
    },
    json(b: unknown) {
      this.body = b;
      return this;
    },
  };
  const next = sinon.stub();
  void createInternalRouteGuard(
    logger as any,
    mode,
    parseTrustedCidrs(opts.cidrs, logger as any),
  )(req, res, next);
  return { logger, res, next };
}

describe('internal-route-guard middleware', () => {
  it('deny: refuses a request with x-forwarded-for', () => {
    const r = run('deny', '/api/v1/users/internal/y', {
      ip: '127.0.0.1',
      headers: { 'x-forwarded-for': '1.2.3.4' },
    });
    expect(r.res.statusCode).to.equal(404);
    expect(r.next.called).to.equal(false);
  });
  it('deny: refuses a request with a forwarded header', () => {
    const r = run('deny', '/api/v1/document/internal/y', {
      ip: '10.0.0.1',
      headers: { forwarded: 'for=1.2.3.4' },
    });
    expect(r.res.statusCode).to.equal(404);
  });
  it('deny: refuses a request with x-real-ip', () => {
    const r = run('deny', '/api/v1/users/internal/y', {
      ip: '127.0.0.1',
      headers: { 'x-real-ip': '1.2.3.4' },
    });
    expect(r.res.statusCode).to.equal(404);
    expect(r.next.called).to.equal(false);
  });
  it('deny: refuses a public socket address', () => {
    const r = run('deny', '/api/v1/users/internal/y', { ip: '8.8.8.8' });
    expect(r.res.statusCode).to.equal(404);
    expect(r.next.called).to.equal(false);
    expect(r.logger.warn.firstCall.args[1]).to.include({
      securityEvent: 'internal_route_public_refused',
    });
  });
  for (const ip of [
    '127.0.0.1',
    '127.1.2.3',
    '::1',
    '::ffff:127.0.0.1',
    '::ffff:7f00:1',
  ]) {
    it(`deny: allows loopback socket ${ip}`, () => {
      const r = run('deny', '/api/v1/users/internal/y', { ip });
      expect(r.next.calledOnce).to.equal(true);
      expect(r.res.statusCode).to.equal(0);
    });
  }
  for (const ip of [
    '172.17.0.1',
    '10.0.0.5',
    '192.168.1.1',
    '169.254.1.1',
    'fd00::1',
    '::ffff:10.0.0.5',
    '::ffff:ac11:1',
  ]) {
    it(`deny: refuses private non-loopback socket ${ip} without a trusted list`, () => {
      const r = run('deny', '/api/v1/users/internal/y', { ip });
      expect(r.res.statusCode).to.equal(404);
      expect(r.next.called).to.equal(false);
    });
  }
  it('log: logs and allows a docker gateway address', () => {
    const r = run('log', '/api/v1/users/internal/y', { ip: '172.17.0.1' });
    expect(r.next.calledOnce).to.equal(true);
    expect(r.res.statusCode).to.equal(0);
    expect(r.logger.warn.firstCall.args[1]).to.include({
      securityEvent: 'internal_route_public_observed',
    });
  });
  it('log: loopback is not logged', () => {
    const r = run('log', '/api/v1/document/internal/y', { ip: '127.0.0.1' });
    expect(r.next.calledOnce).to.equal(true);
    expect(r.logger.warn.called).to.equal(false);
  });
  describe('trusted CIDR list', () => {
    const cidrs = '10.20.0.0/16, fd00::/8';
    it('allows a peer inside the list', () => {
      for (const ip of ['10.20.3.4', '::ffff:10.20.3.4', 'fd00::5']) {
        expect(
          run('deny', '/api/v1/document/internal/y', { ip, cidrs }).next
            .calledOnce,
          ip,
        ).to.equal(true);
      }
    });
    it('refuses a peer outside the list', () => {
      expect(
        run('deny', '/api/v1/document/internal/y', { ip: '10.21.0.1', cidrs })
          .res.statusCode,
      ).to.equal(404);
      expect(
        run('deny', '/api/v1/document/internal/y', { ip: '172.17.0.1', cidrs })
          .res.statusCode,
      ).to.equal(404);
    });
    it('still refuses a forwarded header from a trusted peer', () => {
      const r = run('deny', '/api/v1/document/internal/y', {
        ip: '10.20.3.4',
        cidrs,
        headers: { 'x-forwarded-for': '1.2.3.4' },
      });
      expect(r.res.statusCode).to.equal(404);
      expect(r.next.called).to.equal(false);
    });
    it('ignores malformed entries with a warning and never widens access', () => {
      const bad =
        'garbage, 10.0.0.0/33, 10.0.0.0/-1, 10.0.0.0/, /8, 10.0.0.0/8/8, ::/129, 10.0.0.1';
      const r = run('deny', '/api/v1/document/internal/y', {
        ip: '10.0.0.1',
        cidrs: bad,
      });
      expect(r.res.statusCode).to.equal(404);
      expect(r.logger.warn.callCount).to.be.greaterThan(7);
      expect(JSON.stringify(r.logger.warn.firstCall.args)).to.not.include(
        'securityEvent',
      );
    });
    it('ignores entries that would match every address', () => {
      for (const cidrs of [
        '::ffff:10.20.3.4/32',
        '0.0.0.0/0',
        '::/0',
        '::ffff:0:0/96',
        '::ffff:10.20.3.4/0',
      ]) {
        for (const ip of ['172.18.0.1', '8.8.8.8', '2001:db8::1']) {
          const r = run('deny', '/api/v1/document/internal/y', { ip, cidrs });
          expect(r.res.statusCode, `${cidrs} ${ip}`).to.equal(404);
          expect(r.next.called).to.equal(false);
        }
      }
    });
    it('ignores entries that match unrelated public ranges whatever their spelling', () => {
      for (const cidrs of [
        '0::ffff:10.20.3.4/32',
        '0:0:0:0:0:ffff:10.20.3.4/96',
        '::10.20.3.4/32',
        '::1/32',
        '::/80',
        '::/1',
      ]) {
        for (const ip of ['172.18.0.1', '8.8.8.8']) {
          const r = run('deny', '/api/v1/document/internal/y', { ip, cidrs });
          expect(r.res.statusCode, `${cidrs} ${ip}`).to.equal(404);
        }
      }
    });
    it('still accepts ordinary ranges', () => {
      expect(
        run('deny', '/api/v1/document/internal/y', {
          ip: 'fd00::9',
          cidrs: 'fd00::/8',
        }).next.calledOnce,
      ).to.equal(true);
      expect(
        run('deny', '/api/v1/document/internal/y', {
          ip: '10.9.9.9',
          cidrs: '10.0.0.0/8',
        }).next.calledOnce,
      ).to.equal(true);
    });
    it('reads a mapped entry as its IPv4 prefix', () => {
      const cidrs = '::ffff:10.20.3.4/128';
      expect(
        run('deny', '/api/v1/document/internal/y', { ip: '10.20.3.4', cidrs })
          .next.calledOnce,
      ).to.equal(true);
      expect(
        run('deny', '/api/v1/document/internal/y', { ip: '10.20.3.5', cidrs })
          .res.statusCode,
      ).to.equal(404);
      expect(
        run('deny', '/api/v1/document/internal/y', {
          ip: '10.20.9.9',
          cidrs: '::ffff:10.20.0.0/112',
        }).next.calledOnce,
      ).to.equal(true);
    });
    it('keeps valid entries next to malformed ones', () => {
      expect(
        run('deny', '/api/v1/document/internal/y', {
          ip: '10.20.0.9',
          cidrs: 'junk,10.20.0.0/16',
        }).next.calledOnce,
      ).to.equal(true);
    });
  });
  it('deny: refuses ::ffff:8.8.8.8', () => {
    expect(
      run('deny', '/api/v1/org/internal', { ip: '::ffff:8.8.8.8' }).res
        .statusCode,
    ).to.equal(404);
  });
  it('treats INTERNAL case-insensitively and a trailing /internal', () => {
    expect(
      run('deny', '/api/v1/configurationManager/INTERNAL/aiModelsConfig').res
        .statusCode,
    ).to.equal(404);
    expect(run('deny', '/api/v1/org/internal').res.statusCode).to.equal(404);
    expect(run('deny', '/API/V1/USERS/internal/x').res.statusCode).to.equal(
      404,
    );
  });
  it('denies every service-only namespace, the agent conversations one included', () => {
    for (const p of [
      '/api/v1/agent-harness/internal/x',
      '/api/v1/configurationManager/internal/smtpConfig',
      '/api/v1/connectors/internal/refreshIndividualConnectorToken',
      '/api/v1/control-plane/internal/bindings',
      '/api/v1/conversations/internal/stream',
      '/api/v1/agents/a1b2/conversations/internal/stream',
      '/api/v1/desktop/internal/local-fs/content',
      '/api/v1/document/internal/upload',
      '/api/v1/org/internal',
      '/api/v1/projects/internal/purge',
      '/api/v1/userAccount/internal/password/check',
      '/api/v1/users/internal/admin-users',
    ]) {
      expect(run('deny', p).res.statusCode, p).to.equal(404);
    }
  });
  it('lets a public route whose id reads "internal" through: it is no service namespace', () => {
    for (const p of [
      '/api/v1/skills/internal',
      '/api/v1/skills/internal/body',
      '/api/v1/agents/internal',
      '/api/v1/knowledgeBase/kb-1/records/internal',
      '/internal/y',
    ]) {
      const r = run('deny', p);
      expect(r.next.calledOnce, p).to.equal(true);
      expect(r.res.statusCode, p).to.equal(0);
      expect(r.logger.warn.called, p).to.equal(false);
    }
  });
  it('reads runs of slashes as one and ignores case, as Express routes them', () => {
    for (const p of [
      '/api/v1/users//internal/admin-users',
      '/api/v1/users///internal/',
      '/api/v1//users/internal/admin-users',
      '//api/v1/users/internal/x',
      '/API/V1//Users//INTERNAL/admin-users',
      '/api/v1/agents/a1b2//conversations//internal/stream',
      '/api/v1/configurationManager/internal//aiModelsConfig',
    ]) {
      const r = run('deny', p);
      expect(r.res.statusCode, p).to.equal(404);
      expect(r.next.called, p).to.equal(false);
    }
    for (const p of [
      '/api/v1/skills/internal',
      '/api/v1/skills//internal',
      '/api/v1//skills///internal/',
    ]) {
      expect(run('deny', p).next.calledOnce, p).to.equal(true);
    }
  });
  describe('in front of the real users router', () => {
    // The router's own handlers stand in for its auth: reaching one answers 200 with the route it reached.
    const reached =
      (name: string): RequestHandler =>
      (req, res) => {
        res.status(200).json({ reached: name, url: req.url });
      };
    const container = {
      isBound: () => true,
      get: (id: string) =>
        id === 'AuthMiddleware'
          ? {
              authenticate: reached('authenticate'),
              scopedTokenValidator: () => reached('scopedTokenValidator'),
            }
          : id === 'AppConfig'
            ? {
                cmBackend: 'http://cm',
                scopedJwtSecret: 's',
                maxUserRequestsPerMinute: 60,
              }
            : {},
    } as unknown as Container;
    let server: http.Server;
    let port: number;
    before((done) => {
      const app = express();
      app.use(
        createInternalRouteGuard(
          { warn: sinon.stub(), info: sinon.stub() } as any,
          'deny',
        ),
      );
      app.use('/api/v1/users', createUserRouter(container));
      // A public router whose id may read "internal", mounted as /api/v1/skills is.
      const skills = express.Router();
      skills.get('/:id', reached('skill'));
      app.use('/api/v1/skills', skills);
      server = app.listen(0, '127.0.0.1', () => {
        port = (server.address() as AddressInfo).port;
        done();
      });
    });
    after((done) => {
      server.close(() => done());
    });
    // The path is sent as written: an http client that normalises URLs would hide the case.
    const get = (
      rawPath: string,
      headers: Record<string, string> = {},
    ): Promise<{ status: number; body: any }> =>
      new Promise((resolve, reject) => {
        http
          .request(
            { host: '127.0.0.1', port, path: rawPath, headers },
            (res) => {
              let data = '';
              res.setEncoding('utf8');
              res.on('data', (c: string) => (data += c));
              res.on('end', () =>
                resolve({
                  status: res.statusCode ?? 0,
                  body: JSON.parse(data || '{}'),
                }),
              );
            },
          )
          .on('error', reject)
          .end();
      });
    const PUBLIC = { 'x-forwarded-for': '203.0.113.7' };

    it('Express routes a doubled slash to the internal route, and the guard refuses it from a public caller', async () => {
      // A loopback service call reaches the internal handler through the doubled slash: Express routes it there.
      const service = await get('/api/v1/users//internal/admin-users');
      expect(service.status).to.equal(200);
      expect(service.body.reached).to.equal('scopedTokenValidator');
      expect(service.body.url).to.equal('/internal/admin-users');
      for (const p of [
        '/api/v1/users/internal/admin-users',
        '/api/v1/users//internal/admin-users',
        '/api/v1/users/INTERNAL/admin-users',
        '/API/v1/Users//Internal/admin-users',
      ]) {
        const r = await get(p, PUBLIC);
        expect(r.status, p).to.equal(404);
        expect(r.body, p).to.deep.equal({
          error: { code: 'NOT_FOUND', message: 'Not found' },
        });
      }
    });
    it('leaves a public route whose id reads internal open, with or without a doubled slash', async () => {
      for (const p of ['/api/v1/skills/internal', '/api/v1/skills//internal']) {
        const r = await get(p, PUBLIC);
        expect(r.status, p).to.equal(200);
        expect(r.body.reached, p).to.equal('skill');
      }
    });
  });
  it('does not match lookalike segments', () => {
    for (const p of [
      '/api/v1/knowledgeBase/internals-guide',
      '/not-internal/x',
      '/api/v1/internal-x',
    ]) {
      const r = run('deny', p);
      expect(r.next.calledOnce, p).to.equal(true);
    }
  });
  it('log: calls next and logs path without query', () => {
    const r = run('log', '/api/v1/users/internal/y', { ip: '8.8.8.8' });
    expect(r.next.calledOnce).to.equal(true);
    expect(r.res.statusCode).to.equal(0);
    const [, meta] = r.logger.warn.firstCall.args;
    expect(meta).to.include({
      securityEvent: 'internal_route_public_observed',
      path: '/api/v1/users/internal/y',
    });
    expect(meta.reason).to.be.a('string');
  });
  it('log: rate-limits logging per path', () => {
    const logger = { warn: sinon.stub() };
    const g = createInternalRouteGuard(logger as any, 'log');
    const req: any = {
      path: '/api/v1/org/internal',
      headers: {},
      socket: { remoteAddress: '8.8.8.8' },
    };
    void g(req, {} as any, () => {});
    void g(req, {} as any, () => {});
    expect(logger.warn.callCount).to.equal(1);
  });
  it('ordinary routes from public IPs are untouched and not logged', () => {
    const r = run('deny', '/api/v1/users', {
      ip: '8.8.8.8',
      headers: { 'x-forwarded-for': '1.1.1.1' },
    });
    expect(r.next.calledOnce).to.equal(true);
    expect(r.logger.warn.called).to.equal(false);
  });
  it('deny is read case-insensitively and trimmed; an explicit log stays log', () => {
    expect(resolveInternalRouteMode('log')).to.equal('log');
    expect(resolveInternalRouteMode('deny')).to.equal('deny');
    expect(resolveInternalRouteMode('DENY')).to.equal('deny');
    expect(resolveInternalRouteMode(' Deny \n')).to.equal('deny');
  });

  it('warns on an unknown mode and denies', () => {
    const logger = { warn: sinon.stub() };
    for (const raw of ['enforce', 'true', 'dney']) {
      expect(resolveInternalRouteMode(raw, logger as any)).to.equal('deny');
    }
    expect(logger.warn.callCount).to.equal(3);
  });

  describe('an unset or blank mode is deny on either security profile', () => {
    const profiles: Array<[string, string | undefined]> = [
      ['hardened', 'true'],
      ['hardened (ON)', 'ON'],
      ['compatibility (unset)', undefined],
      ['compatibility (false)', 'false'],
    ];
    const cases: Array<[string | undefined, 'log' | 'deny']> = [
      [undefined, 'deny'],
      ['', 'deny'],
      ['   ', 'deny'],
      ['log', 'log'],
      ['LOG', 'log'],
      [' Log ', 'log'],
      ['deny', 'deny'],
      ['bogus', 'deny'],
    ];
    for (const [label, hardened] of profiles) {
      for (const [value, expected] of cases) {
        it(`${label}, ${JSON.stringify(value)} -> ${expected}`, () => {
          const saved = process.env.PIPESHUB_HARDENED;
          try {
            if (hardened === undefined) delete process.env.PIPESHUB_HARDENED;
            else process.env.PIPESHUB_HARDENED = hardened;
            expect(resolveInternalRouteMode(value)).to.equal(expected);
          } finally {
            if (saved === undefined) delete process.env.PIPESHUB_HARDENED;
            else process.env.PIPESHUB_HARDENED = saved;
          }
        });
      }
    }
    it('a blank value does not warn', () => {
      const logger = { warn: sinon.stub() };
      resolveInternalRouteMode('', logger as any);
      resolveInternalRouteMode(undefined, logger as any);
      expect(logger.warn.called).to.equal(false);
    });
  });
});
