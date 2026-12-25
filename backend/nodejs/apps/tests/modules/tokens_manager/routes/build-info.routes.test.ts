import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { Container } from 'inversify';
import type { NextFunction, Request, Response } from 'express';
import {
  createBuildInfoRouter,
  type BuildInfoRouterDeps,
} from '../../../../src/modules/tokens_manager/routes/build-info.routes';
import { userAdminCheck } from '../../../../src/modules/user_management/middlewares/userAdminCheck';
import { NotFoundError } from '../../../../src/libs/errors/http.errors';
import { BUILD_EDITION, buildInfoOffered } from '../../../../src/edition';
import { createMockRequest } from '../../../helpers/mock-request';

const authenticate = sinon.stub();

function routeOf(deps?: BuildInfoRouterDeps) {
  const container = new Container();
  container.bind('AuthMiddleware').toConstantValue({ authenticate });
  const router = createBuildInfoRouter(container, deps);
  const layer = (router as any).stack.find((l: any) => l.route?.path === '/');
  return {
    methods: layer.route.methods as Record<string, boolean>,
    handlers: layer.route.stack.map((s: any) => s.handle) as Array<
      (req: Request, res: Response, next: NextFunction) => unknown
    >,
  };
}

function fakeRes() {
  const res: any = { headers: {} as Record<string, string> };
  res.status = sinon.stub().returns(res);
  res.json = sinon.stub().returns(res);
  res.setHeader = (k: string, v: string) => {
    res.headers[k] = v;
  };
  return res;
}

describe('GET /api/v1/build-info', () => {
  it('is a GET that signs the caller in, requires config:read of a token, then an org admin', async () => {
    const { methods, handlers } = routeOf();
    expect(methods.get).to.equal(true);
    expect(handlers).to.have.length(4);
    expect(handlers[2]).to.equal(userAdminCheck);
    expect((handlers[1] as any).requiredScopes).to.deep.equal(['config:read']);
    const run = (user: Record<string, unknown>) =>
      new Promise<unknown>((resolve) =>
        handlers[1]!(createMockRequest({ user }), fakeRes(), resolve as NextFunction),
      );
    expect(await run({ isOAuth: true, oauthScopes: ['kb:read'] }), 'a token without config:read').to.be.an('error');
    expect(await run({ isOAuth: true, oauthScopes: ['config:read'] }), 'a token with config:read').to.equal(undefined);
    expect(await run({ isOAuth: false }), 'a session token').to.equal(undefined);
  });

  it('answers the edition, version and commit the image was built with, uncached', () => {
    const { handlers } = routeOf({
      offered: () => true,
      edition: 'community',
      build: () => ({ version: '1.4.0', commitId: 'e95035cfd1' }),
    });
    const res = fakeRes();
    const next = sinon.stub();
    handlers[3]!(createMockRequest(), res, next);
    expect(next.called).to.equal(false);
    expect(res.status.calledWith(200)).to.equal(true);
    expect(res.json.firstCall.args[0]).to.deep.equal({
      edition: 'community',
      version: '1.4.0',
      commitId: 'e95035cfd1',
    });
    expect(res.headers['Cache-Control']).to.equal('no-store');
  });

  it('keeps an unset version or commit as null', () => {
    const { handlers } = routeOf({
      offered: () => true,
      edition: 'community',
      build: () => ({ version: null, commitId: 'abc1234' }),
    });
    const res = fakeRes();
    handlers[3]!(createMockRequest(), res, sinon.stub() as unknown as NextFunction);
    expect(res.json.firstCall.args[0]).to.include({ version: null, commitId: 'abc1234' });
  });

  it('is not found where the edition does not offer it', () => {
    const { handlers } = routeOf({
      offered: () => false,
      edition: 'community',
      build: () => ({ version: '1.4.0', commitId: 'e95035cfd1' }),
    });
    const res = fakeRes();
    const next = sinon.stub();
    handlers[3]!(createMockRequest(), res, next);
    expect(next.firstCall.args[0]).to.be.instanceOf(NotFoundError);
    expect(res.json.called).to.equal(false);
    expect(res.headers['Cache-Control']).to.equal('no-store');
  });

  it("this build's edition seam", () => {
    expect(['community', 'enterprise']).to.include(BUILD_EDITION);
    expect(typeof buildInfoOffered()).to.equal('boolean');
  });
});
