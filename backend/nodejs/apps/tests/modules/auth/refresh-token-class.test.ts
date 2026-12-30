import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import jwt from 'jsonwebtoken';
import { MongoActivityRepository } from '../../../src/libs/repositories/activity/mongo';
import { getUserRepository, setUserRepository } from '../../../src/libs/repositories/user';
import { setSessionFamilyRepository } from '../../../src/libs/repositories/session-family';
import { isAppSession } from '../../../src/libs/services/token-class';
import { UserAccountController } from '../../../src/modules/auth/controller/userAccount.controller';
import { UserActivities } from '../../../src/modules/auth/schema/userActivities.schema';
import { UserCredentials } from '../../../src/modules/auth/schema/userCredentials.schema';
import { Org } from '../../../src/modules/user_management/schema/org.schema';
import { InMemorySessionFamilies } from '../../support/auth/in-memory-session-families';
import { createMockQuery } from '../../helpers/mock-mongo';

const USER = '64b000000000000000000001';
const ORG = '64b000000000000000000002';

// A page signed in before its token named a class gets one that does from an ordinary refresh, so it can renew itself.
describe('the access token an ordinary refresh answers with', () => {
  let users: ReturnType<typeof getUserRepository>;
  beforeEach(() => {
    users = getUserRepository();
    setSessionFamilyRepository(new InMemorySessionFamilies());
    sinon.stub(MongoActivityRepository.prototype, 'latestSessionEnding').resolves(null);
    sinon.stub(UserActivities, 'create').resolves({} as never);
    sinon.stub(UserCredentials, 'findOneAndUpdate').resolves({ isBlocked: false } as never);
    sinon.stub(Org, 'findOne').returns(createMockQuery({ _id: ORG, accountType: 'business' }) as never);
  });
  afterEach(() => {
    setUserRepository(users);
    sinon.restore();
  });

  const refresh = async (kind: 'user' | 'service') => {
    setUserRepository({ getAccountState: async () => ({ kind, isDisabled: false }) } as never);
    const logger = { info: sinon.stub(), debug: sinon.stub(), warn: sinon.stub(), error: sinon.stub() };
    const iam = { getUserById: sinon.stub().resolves({ statusCode: 200, data: { _id: USER, orgId: ORG, email: 'a@example.com', role: 'member' } }) };
    const controller = new UserAccountController(
      { jwtSecret: 'jwt', scopedJwtSecret: 'scoped' } as never, iam as never, {} as never, {} as never, {} as never, logger as never, {} as never, {} as never,
    );
    const { refreshToken } = await (controller as unknown as { sessions: { start(u: string, o: string): Promise<{ refreshToken: string }> } }).sessions.start(USER, ORG);
    const req = { tokenPayload: jwt.decode(refreshToken), verifiedToken: refreshToken, headers: {}, ip: '127.0.0.1' };
    const res = { locals: {}, status: sinon.stub().returnsThis(), json: sinon.stub().returnsThis() };
    const next = sinon.stub();
    await controller.getAccessTokenFromRefreshToken(req as never, res as never, next);
    return { next, body: res.json.firstCall?.args[0] as { accessToken: string } | undefined, before: jwt.decode(refreshToken) as jwt.JwtPayload };
  };

  it('is the app\'s own session, of the same start', async () => {
    const { next, body, before } = await refresh('user');
    expect(next.firstCall?.args[0]).to.equal(undefined);
    const claims = jwt.verify(body!.accessToken, 'jwt') as jwt.JwtPayload;
    expect(isAppSession(claims as never)).to.equal(true);
    expect(claims.sst).to.equal(before.sst);
  });

  it('is refused for an account that is not a person', async () => {
    const { next, body } = await refresh('service');
    expect(body).to.equal(undefined);
    expect(next.calledOnce).to.equal(true);
  });
});
