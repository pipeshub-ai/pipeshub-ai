import { expect } from 'chai';
import type { NextFunction, Response } from 'express';
import { readFileSync } from 'fs';
import jwt from 'jsonwebtoken';
import { join } from 'path';
import sinon from 'sinon';
import { MongoActivityRepository } from '../../../src/libs/repositories/activity/mongo';
import { HarnessActorAuthority } from '../../../src/libs/repositories/agent-harness/actor-authority/mongo';
import { setDashboardRepository } from '../../../src/libs/repositories/dashboard';
import { getUserRepository } from '../../../src/libs/repositories/user';
import { APP_SESSION_REQUIRED } from '../../../src/libs/middlewares/require-app-session.middleware';
import type { AuthenticatedUserRequest } from '../../../src/libs/middlewares/types';
import * as orgUtils from '../../../src/modules/user_management/utils/org.utils';
import { DASHBOARDS_AVAILABLE } from '../../../src/modules/dashboards/availability';
import { DashboardsFeature } from '../../../src/modules/dashboards/feature';
import { DashboardsHttp, OPERATIONS, refusalOf } from './support/dashboards-http';
import { ADA, DASHBOARD, oneDashboard, ORG, twoTiles } from './support/fake-dashboards';

describe('dashboards: availability', () => {
  afterEach(() => {
    sinon.restore();
    setDashboardRepository();
  });

  it('is off', () => {
    expect(DASHBOARDS_AVAILABLE).to.equal(false);
  });

  it('is a literal in code: no setting or environment variable turns it on', () => {
    const source = readFileSync(join(__dirname, '../../../src/modules/dashboards/availability.ts'), 'utf8');
    expect(source).to.match(/^export const DASHBOARDS_AVAILABLE: boolean = false;$/m);
    expect(source).not.to.match(/process\.env|import /);
  });

  it('the routes stay off until a token handed to a program can change nothing through any of them', async () => {
    const programs = new HarnessActorAuthority(() => 'secret', async () => ({ orgId: ORG, email: 'ada@example.com', role: 'member' }));
    sinon.stub(MongoActivityRepository.prototype, 'latestSessionEnding').resolves(null);
    sinon.stub(orgUtils, 'findActiveOrgById').resolves({ accountType: 'business' } as never);
    sinon.stub(getUserRepository(), 'getAuthSnapshot').resolves({ role: 'member' } as never);
    sinon.stub(getUserRepository(), 'getRoleSnapshot').resolves({ role: 'member' } as never);
    sinon.stub(DashboardsFeature, 'isOn').resolves(true);
    setDashboardRepository(oneDashboard());
    const given = await programs.authorize(ORG, ADA);
    if (!('authorization' in given)) throw new Error(given.refused);
    const api = new DashboardsHttp();
    await api.start({
      authenticate: (req: AuthenticatedUserRequest, _res: Response, next: NextFunction) => {
        req.user = jwt.verify(req.headers.authorization!.split(' ')[1]!, 'secret') as Record<string, unknown>;
        next();
      },
    });
    try {
      const changing: string[] = [];
      for (const { method, path, body, appOnly } of OPERATIONS(DASHBOARD, twoTiles())) {
        // Who asks is looked at before what is asked: an empty question to a route that changes something goes no further.
        const got = await api.call(method, path, { authorization: given.authorization }, appOnly && body ? {} : body);
        // It may read, as whoever it acts for. That it can also shows that the token is a good one.
        if (!appOnly) expect([200, 409], `${method} ${path}: ${got.text}`).to.include(got.status);
        else if (refusalOf(got).code !== APP_SESSION_REQUIRED) changing.push(`${method} ${path}`);
      }
      expect(DASHBOARDS_AVAILABLE ? changing : [], 'refused, or the routes are off').to.deep.equal([]);
    } finally {
      await api.stop();
    }
  });
});
