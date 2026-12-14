import { expect } from 'chai';
import type { NextFunction } from 'express';
import sinon from 'sinon';
import { readFileSync } from 'node:fs';
import nodePath from 'node:path';
import {
  createInternalRouteGuard,
  createInternalRouteGuardFromEnv,
  parseTrustedCidrs,
  parseTrustedPaths,
} from '../../../src/libs/middlewares/internal-route-guard.middleware';
import { assertNotLogged } from '../../helpers/mock-logger';

const PAID = '/api/v1/document/internal/paid-results/';

function run(
  mode: 'log' | 'deny',
  path: string,
  o: {
    ip: string;
    cidrs?: string;
    paths?: string;
    headers?: Record<string, string>;
  },
) {
  const logger = { warn: sinon.stub(), info: sinon.stub() };
  const req: any = {
    baseUrl: '',
    path,
    headers: o.headers ?? {},
    socket: { remoteAddress: o.ip },
  };
  const res: any = {
    statusCode: 0,
    status(c: number) {
      this.statusCode = c;
      return this;
    },
    json() {
      return this;
    },
  };
  const next = sinon.stub();
  void createInternalRouteGuard(
    logger as any,
    mode,
    parseTrustedCidrs(o.cidrs, logger as any),
    parseTrustedPaths(o.paths, logger as any),
  )(req, res, next);
  return { logger, res, next };
}

describe('internal-route-guard: trusted peers reach only the listed prefixes', () => {
  const o = { ip: '10.244.1.7', cidrs: '10.244.0.0/16', paths: PAID };

  it('deny: admits a trusted peer on a listed prefix', () => {
    expect(run('deny', `${PAID}presign`, o).next.calledOnce).to.equal(true);
    expect(run('deny', `${PAID}rec-1/delete`, o).next.calledOnce).to.equal(
      true,
    );
  });
  for (const path of [
    '/api/v1/configurationManager/internal/aiModelsConfig',
    '/api/v1/users/internal/admin-users',
    '/api/v1/document/internal/abc/download',
    '/api/v1/document/internal/paid-results',
    `${PAID}../abc/download`,
    `${PAID}%2e%2e/abc/download`,
    '/api/v1/document/internal/paid-results//x',
  ]) {
    it(`deny: refuses a trusted peer on ${path}`, () => {
      const r = run('deny', path, o);
      expect(r.res.statusCode).to.equal(404);
      expect(r.next.called).to.equal(false);
      expect(r.logger.warn.firstCall.args[1]).to.include({
        securityEvent: 'internal_route_public_refused',
        reason: 'path_not_trusted',
      });
    });
    it(`log: logs and continues for a trusted peer on ${path}`, () => {
      const r = run('log', path, o);
      expect(r.next.calledOnce).to.equal(true);
      expect(r.logger.warn.firstCall.args[1]).to.include({
        securityEvent: 'internal_route_public_observed',
      });
    });
  }
  it('forwarded headers never make a request trusted', () => {
    const forwardedHeaders: Record<string, string>[] = [
      { 'x-forwarded-for': '10.244.1.7' },
      { forwarded: 'for=10.244.1.7' },
      { 'x-real-ip': '10.244.1.7' },
    ];
    for (const headers of forwardedHeaders) {
      const r = run('deny', `${PAID}presign`, { ...o, headers });
      expect(r.res.statusCode).to.equal(404);
    }
  });
  it('an untrusted peer is refused even on a listed prefix', () => {
    expect(
      run('deny', `${PAID}presign`, { ...o, ip: '8.8.8.8' }).res.statusCode,
    ).to.equal(404);
    expect(
      run('deny', `${PAID}presign`, { ...o, ip: '10.9.9.9' }).res.statusCode,
    ).to.equal(404);
  });
  it('loopback keeps every internal route', () => {
    expect(
      run('deny', '/api/v1/users/internal/admin-users', {
        ...o,
        ip: '127.0.0.1',
      }).next.calledOnce,
    ).to.equal(true);
  });
  it('with the variable unset the trusted CIDRs behave as before', () => {
    const r = run('deny', '/api/v1/users/internal/admin-users', {
      ...o,
      paths: undefined,
    });
    expect(r.next.calledOnce).to.equal(true);
  });
  for (const paths of ['', '   ', ',', 'junk', '/api/, internal/x/, ../internal/']) {
    it(`a set but unusable list (${JSON.stringify(paths)}) trusts no path: fail closed`, () => {
      for (const path of [`${PAID}presign`, '/api/v1/users/internal/admin-users']) {
        const r = run('deny', path, { ...o, paths });
        expect(r.res.statusCode, path).to.equal(404);
        expect(r.next.called).to.equal(false);
      }
      // loopback is unaffected
      expect(
        run('deny', '/api/v1/users/internal/x', { ...o, paths, ip: '127.0.0.1' })
          .next.calledOnce,
      ).to.equal(true);
    });
  }
  it('warns once when the list is set but unusable', () => {
    const logger = { warn: sinon.stub() };
    expect(parseTrustedPaths('', logger as any)).to.deep.equal([]);
    expect(logger.warn.calledOnce).to.equal(true);
  });
  it('malformed prefixes are skipped and never widen access', () => {
    const logger = { warn: sinon.stub() };
    expect(
      parseTrustedPaths(
        '/api/, /x/internal, internal/x/, /a/internal/../b/, /ok/internal/',
        logger as any,
      ),
    ).to.deep.equal(['/x/internal', '/ok/internal/']);
    expect(logger.warn.callCount).to.equal(3);
  });
});

describe('internal-route-guard: an entry without a trailing slash is one exact path', () => {
  const EXACT = '/api/v1/org/internal/platform-root';
  const o = { ip: '10.244.1.7', cidrs: '10.244.0.0/16', paths: `${PAID},${EXACT}` };
  it('admits that path and the prefix, nothing near either', () => {
    expect(run('deny', EXACT, o).next.calledOnce).to.equal(true);
    expect(run('deny', `${PAID}presign`, o).next.calledOnce).to.equal(true);
    for (const path of [
      `${EXACT}/x`,
      `${EXACT}s`,
      '/api/v1/org/internal/trial',
      '/api/v1/org/internal',
    ]) {
      expect(run('deny', path, o).res.statusCode, path).to.equal(404);
    }
  });
});

describe('internal-route-guard: trusted CIDRs must be private address space', () => {
  const accepted = (cidrs: string, ip: string) =>
    run('deny', '/api/v1/document/internal/y', { ip, cidrs }).next.calledOnce;
  it('refuses public and over-wide ranges', () => {
    const publicRanges: [string, string][] = [
      ['64.0.0.0/2', '93.184.216.34'],
      ['160.0.0.0/3', '172.217.0.1'],
      ['0.0.0.0/5', '1.1.1.1'],
      ['10.0.0.0/7', '11.2.3.4'],
      ['11.0.0.0/8', '11.2.3.4'],
      ['169.254.0.0/16', '169.254.169.254'],
    ];
    for (const [cidrs, ip] of publicRanges) {
      expect(accepted(cidrs, ip), `${cidrs} ${ip}`).to.equal(false);
    }
  });
  it('accepts RFC 1918, CGNAT and unique-local ranges', () => {
    const privateRanges: [string, string][] = [
      ['10.244.0.0/16', '10.244.3.3'],
      ['172.16.0.0/12', '172.20.1.1'],
      ['192.168.0.0/16', '192.168.1.1'],
      ['100.64.0.0/10', '100.100.1.1'],
      ['fd00::/8', 'fd00::9'],
    ];
    for (const [cidrs, ip] of privateRanges) {
      expect(accepted(cidrs, ip), `${cidrs} ${ip}`).to.equal(true);
    }
  });
});

describe('internal-route-guard: the refusal line logs the path as pathForLog shows it', () => {
  it('an email in a refused trusted-peer path is logged as a marker, never as sent', () => {
    const r = run('deny', '/api/v1/users/internal/alice@example.test', {
      ip: '10.244.1.7',
      cidrs: '10.244.0.0/16',
      paths: PAID,
    });
    expect(r.res.statusCode).to.equal(404);
    const [, meta] = r.logger.warn.firstCall.args;
    expect(meta.reason).to.equal('path_not_trusted');
    expect(meta.path).to.equal('/api/v1/users/internal/[not an id]');
    assertNotLogged(r.logger, 'alice@example.test', 'alice');
  });
  it('an untrusted peer path keeps its id segments', () => {
    const r = run('log', '/api/v1/users/internal/0123456789abcdef01234567', {
      ip: '8.8.8.8',
    });
    const [, meta] = r.logger.warn.firstCall.args;
    expect(meta.path).to.equal('/api/v1/users/internal/0123456789abcdef01234567');
  });
});

describe('internal-route-guard: log mode throttles by address family too', () => {
  const hit = (guard: any, ip: string) =>
    void guard(
      { baseUrl: '', path: `${PAID}rec-1/a.json`, headers: {}, socket: { remoteAddress: ip } } as any,
      {} as any,
      sinon.stub() as unknown as NextFunction,
    );
  it('an IPv4 line does not hide an IPv6 one; a mapped IPv4 peer shares the IPv4 slot', () => {
    const logger = { warn: sinon.stub(), info: sinon.stub() };
    const guard = createInternalRouteGuard(logger as any, 'log');
    hit(guard, '8.8.8.8');
    hit(guard, '::ffff:8.8.4.4');
    expect(logger.warn.callCount).to.equal(1);
    hit(guard, '2001:4860::8888');
    expect(logger.warn.callCount).to.equal(2);
    hit(guard, '2001:4860::8844');
    expect(logger.warn.callCount).to.equal(2);
  });
});

describe('internal-route-guard: log mode throttles by route family, not by record', () => {
  it('200 distinct paid-result records from one peer log once', () => {
    const logger = { warn: sinon.stub(), info: sinon.stub() };
    const guard = createInternalRouteGuard(
      logger as any,
      'log',
      parseTrustedCidrs('10.244.0.0/16'),
      parseTrustedPaths(PAID),
    );
    for (let i = 0; i < 200; i++) {
      const req: any = {
        path: `${PAID}rec-${i}/files/a.json`,
        headers: {},
        socket: { remoteAddress: '10.244.1.7' },
      };
      void guard(req, {} as any, sinon.stub() as unknown as NextFunction);
    }
    // all of them are admitted (trusted peer on a listed prefix), so none is logged
    expect(logger.warn.callCount).to.equal(0);
  });
  it('200 distinct records from an untrusted peer log once per family', () => {
    const logger = { warn: sinon.stub(), info: sinon.stub() };
    const next = sinon.stub();
    const guard = createInternalRouteGuard(logger as any, 'log');
    for (let i = 0; i < 200; i++) {
      const req: any = {
        path: `${PAID}rec-${i}/files/a.json`,
        headers: {},
        socket: { remoteAddress: '10.244.1.7' },
      };
      void guard(req, {} as any, next);
    }
    expect(next.callCount).to.equal(200);
    expect(logger.warn.callCount).to.equal(1);
    // a different family still logs
    void guard(
      {
        path: '/api/v1/users/internal/admin-users',
        headers: {},
        socket: { remoteAddress: '10.244.1.7' },
      } as any,
      {} as any,
      next,
    );
    expect(logger.warn.callCount).to.equal(2);
  });
});

describe('internal-route-guard: the environment wiring', () => {
  const req = (path: string, ip: string): any => ({
    path,
    headers: {},
    socket: { remoteAddress: ip },
  });
  const res = (): any => {
    const r: any = { statusCode: 0 };
    r.status = (c: number) => {
      r.statusCode = c;
      return r;
    };
    r.json = () => r;
    return r;
  };
  const logger: any = { warn: sinon.stub(), info: sinon.stub() };
  it('INTERNAL_ROUTES_TRUSTED_PATHS reaches the guard', () => {
    const guard = createInternalRouteGuardFromEnv(logger, {
      INTERNAL_ROUTES_PUBLIC_ACCESS: 'deny',
      INTERNAL_ROUTES_TRUSTED_CIDRS: '10.244.0.0/16',
      INTERNAL_ROUTES_TRUSTED_PATHS: PAID,
    });
    const ok = sinon.stub();
    void guard(req(`${PAID}presign`, '10.244.1.7'), res(), ok);
    expect(ok.calledOnce).to.equal(true);
    const refused = res();
    const no = sinon.stub();
    void guard(req('/api/v1/users/internal/admin-users', '10.244.1.7'), refused, no);
    expect(refused.statusCode).to.equal(404);
    expect(no.called).to.equal(false);
  });
  it('an empty INTERNAL_ROUTES_TRUSTED_PATHS trusts nothing', () => {
    const guard = createInternalRouteGuardFromEnv(logger, {
      INTERNAL_ROUTES_PUBLIC_ACCESS: 'deny',
      INTERNAL_ROUTES_TRUSTED_CIDRS: '10.244.0.0/16',
      INTERNAL_ROUTES_TRUSTED_PATHS: '',
    });
    const refused = res();
    void guard(
      req(`${PAID}presign`, '10.244.1.7'),
      refused,
      sinon.stub() as unknown as NextFunction,
    );
    expect(refused.statusCode).to.equal(404);
  });
  it('app.ts builds the guard through that function', () => {
    const src = readFileSync(
      nodePath.join(__dirname, '../../../src/app.ts'),
      'utf8',
    );
    expect(src).to.match(/createInternalRouteGuardFromEnv\(\s*this\.logger,\s*process\.env\s*\)/);
  });
});

describe('internal-route-guard: throttle keys', () => {
  const call = (guard: any, path: string, ip: string, headers: any = {}) =>
    void guard({ path, headers, socket: { remoteAddress: ip } }, {} as any, sinon.stub());
  it('trusted parsing traffic does not hide a forwarded or untrusted request in the same family', () => {
    const logger = { warn: sinon.stub(), info: sinon.stub() };
    // log mode, CIDRs listed but the path is not: the trusted peer is logged as "path_not_trusted"
    const guard = createInternalRouteGuard(
      logger as any,
      'log',
      parseTrustedCidrs('10.244.0.0/16'),
      ['/other/internal/'],
    );
    call(guard, `${PAID}r1/x`, '10.244.1.7');
    call(guard, `${PAID}r2/x`, '10.244.1.7');
    expect(logger.warn.callCount).to.equal(1);
    call(guard, `${PAID}r3/x`, '10.244.1.7', { 'x-forwarded-for': '1.2.3.4' });
    call(guard, `${PAID}r4/x`, '8.8.8.8');
    const reasons = logger.warn.getCalls().map((c: any) => c.args[1].reason);
    expect(reasons).to.deep.equal([
      'path_not_trusted',
      'forwarded_header',
      'untrusted_socket_address',
    ]);
  });
  it('different documents under one route share a slot (the id collapses)', () => {
    const logger = { warn: sinon.stub(), info: sinon.stub() };
    const guard = createInternalRouteGuard(logger as any, 'log');
    for (const id of ['a1b2c3d4e5f6a1b2c3d4e5f6', '0123456789abcdef01234567', 'ffffffffffffffffffffffff']) {
      call(guard, `/api/v1/document/internal/${id}/download`, '10.1.1.1');
    }
    expect(logger.warn.callCount).to.equal(1);
  });
  it('warns at start when trusted CIDRs are set without trusted paths', () => {
    const logger = { warn: sinon.stub(), info: sinon.stub() };
    createInternalRouteGuardFromEnv(logger as any, { INTERNAL_ROUTES_TRUSTED_CIDRS: '10.244.0.0/16' });
    expect(logger.warn.calledOnce).to.equal(true);
    expect(String(logger.warn.firstCall.args[0])).to.contain('every internal route');
    const quiet = { warn: sinon.stub(), info: sinon.stub() };
    createInternalRouteGuardFromEnv(quiet as any, { INTERNAL_ROUTES_TRUSTED_CIDRS: '10.244.0.0/16', INTERNAL_ROUTES_TRUSTED_PATHS: PAID });
    createInternalRouteGuardFromEnv(quiet as any, {});
    expect(quiet.warn.called).to.equal(false);
  });
});
