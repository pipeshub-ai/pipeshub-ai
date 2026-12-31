import { expect } from 'chai';
import { readFileSync } from 'fs';
import jwt from 'jsonwebtoken';
import { join } from 'path';
import sinon from 'sinon';
import { MongoActivityRepository } from '../../../src/libs/repositories/activity/mongo';
import { HarnessActorAuthority } from '../../../src/libs/repositories/agent-harness/actor-authority/mongo';
import { requireAppSession } from '../../../src/libs/middlewares/require-app-session.middleware';
import * as orgUtils from '../../../src/modules/user_management/utils/org.utils';
import { DASHBOARDS_AVAILABLE } from '../../../src/modules/dashboards/availability';

describe('dashboards: availability', () => {
  afterEach(() => sinon.restore());

  it('is off', () => {
    expect(DASHBOARDS_AVAILABLE).to.equal(false);
  });

  it('is a literal in code: no setting or environment variable turns it on', () => {
    const source = readFileSync(join(__dirname, '../../../src/modules/dashboards/availability.ts'), 'utf8');
    expect(source).to.match(/^export const DASHBOARDS_AVAILABLE: boolean = false;$/m);
    expect(source).not.to.match(/process\.env|import /);
  });

  it("the routes stay off until every program's token is refused here", async () => {
    const [orgId, userId] = ['64f0c0ffee0000000000000a', '64f0c0ffee0000000000000b'];
    sinon.stub(MongoActivityRepository.prototype, 'latestSessionEnding').resolves(null);
    sinon.stub(orgUtils, 'findActiveOrgById').resolves({ accountType: 'business' } as never);
    const programs = new HarnessActorAuthority(() => 'secret', async () => ({ orgId, email: 'ada@example.com', role: 'member' }));
    const given = await programs.authorize(orgId, userId);
    if (!('authorization' in given)) throw new Error(given.refused);
    const [, token] = given.authorization.split(' ');
    const next = sinon.stub();
    requireAppSession({ user: jwt.verify(token!, 'secret'), headers: {} } as never, {} as never, next);
    expect(next.calledOnce).to.equal(true);
    const refused = next.firstCall.args[0] !== undefined;
    expect(refused || !DASHBOARDS_AVAILABLE, 'refused, or the routes are off').to.equal(true);
  });
});
