import { expect } from 'chai';
import sinon from 'sinon';
import { Types } from 'mongoose';
import { OAuthAccessToken } from '../../../src/modules/oauth_provider/schema/oauth.access_token.schema';
import { OAuthRefreshToken } from '../../../src/modules/oauth_provider/schema/oauth.refresh_token.schema';
import { AuthorizationCode } from '../../../src/modules/oauth_provider/schema/authorization_code.schema';
import { OAuthDeviceCode } from '../../../src/modules/oauth_provider/schema/oauth.device_code.schema';
import { OAuthAgentRegistration } from '../../../src/modules/oauth_provider/schema/oauth.agent_registration.schema';
import { MongoOAuthTokenRepository } from '../../../src/libs/repositories/oauth-token/mongo';
import { AgentRegistrationStatus } from '../../../src/libs/repositories/oauth-token/types';
import { asRequestUser } from '../../helpers/request-org-context';

const repo = new MongoOAuthTokenRepository();
const id = (): string => new Types.ObjectId().toHexString();
const filterOf = (stub: { firstCall: { args: unknown[] } }): Record<string, unknown> =>
  stub.firstCall.args[0] as unknown as Record<string, unknown>;
const LIVE = [AgentRegistrationStatus.CLAIMED, AgentRegistrationStatus.CONSUMED];

describe('MongoOAuthTokenRepository: grants and agent registrations', () => {
  afterEach(() => sinon.restore());

  describe('hasGrantRowsSince', () => {
    it('is true when any grant collection still has a live or recent row of the client', async () => {
      const exists = [OAuthAccessToken, OAuthRefreshToken, AuthorizationCode, OAuthDeviceCode].map((m, i) =>
        sinon.stub(m, 'exists').resolves((i === 2 ? { _id: new Types.ObjectId() } : null) as never),
      );
      const since = new Date(1_000);
      expect(await repo.hasGrantRowsSince('client-1', since)).to.equal(true);
      const filter = filterOf(exists[0] as unknown as sinon.SinonStub) as unknown as { clientId: unknown; $or: Array<Record<string, { $gt: Date }>> };
      expect(filter.clientId).to.deep.equal({ $eq: 'client-1' });
      expect(filter.$or[1]?.createdAt?.$gt).to.equal(since);
    });

    it('is false when no collection has one', async () => {
      for (const m of [OAuthAccessToken, OAuthRefreshToken, AuthorizationCode, OAuthDeviceCode])
        sinon.stub(m, 'exists').resolves(null as never);
      expect(await repo.hasGrantRowsSince('client-1', new Date())).to.equal(false);
    });
  });

  it('revokeAllForUser revokes the live access and refresh tokens of the user in the org the call runs as', async () => {
    const access = sinon.stub(OAuthAccessToken, 'updateMany').resolves({} as never);
    const refresh = sinon.stub(OAuthRefreshToken, 'updateMany').resolves({} as never);
    const user = id();
    const orgId = id();
    await asRequestUser({ orgId }, () => repo.revokeAllForUser(user));
    for (const stub of [access, refresh]) {
      const filter = filterOf(stub) as { userId: { $eq: Types.ObjectId }; orgId: unknown; isRevoked: unknown };
      expect(String(filter.userId.$eq)).to.equal(user);
      expect(filter.orgId).to.equal(orgId);
      expect(filter.isRevoked).to.deep.equal({ $eq: false });
      expect(stub.firstCall.args[1]).to.include({ isRevoked: true });
    }
  });

  describe('agent registrations', () => {
    const row = { _id: new Types.ObjectId(), status: AgentRegistrationStatus.PENDING };

    it('finds by id, claim hash and attempt hash, and answers null for an invalid id or no row', async () => {
      const findOne = sinon.stub(OAuthAgentRegistration, 'findOne');
      findOne.onCall(0).resolves(row as never);
      findOne.onCall(1).resolves(null as never);
      findOne.onCall(2).resolves(row as never);

      expect((await repo.findAgentRegistrationById(String(row._id)))?.status).to.equal(AgentRegistrationStatus.PENDING);
      expect(await repo.findAgentRegistrationByClaimHash('h1')).to.equal(null);
      expect(await repo.findAgentRegistrationByAttemptHash('h2')).to.not.equal(null);
      expect(await repo.findAgentRegistrationById('nope')).to.equal(null);
      expect(findOne.callCount).to.equal(3);
      expect(findOne.secondCall.args[0]).to.deep.equal({ claimTokenHash: { $eq: 'h1' } });
      expect(findOne.thirdCall.args[0]).to.deep.equal({ attemptTokenHash: { $eq: 'h2' } });
    });

    it('creates a registration', async () => {
      sinon.stub(OAuthAgentRegistration, 'create').resolves(row as never);
      const created = await repo.createAgentRegistration({} as never);
      expect(created._id).to.equal(String(row._id));
    });

    it('starts an attempt, decides and consumes only from the expected status', async () => {
      const updateOne = sinon.stub(OAuthAgentRegistration, 'updateOne');
      updateOne.onCall(0).resolves({ modifiedCount: 1 } as never);
      updateOne.onCall(1).resolves({ modifiedCount: 0 } as never);
      updateOne.onCall(2).resolves({ modifiedCount: 1 } as never);
      const reg = id();
      const user = id();
      const org = id();

      expect(await repo.startAgentClaimAttempt(reg, {} as never)).to.equal(true);
      expect(await repo.decideAgentRegistration(reg, { status: AgentRegistrationStatus.REVOKED })).to.equal(false);
      expect(
        await repo.decideAgentRegistration(reg, {
          status: AgentRegistrationStatus.CLAIMED,
          userId: user,
          orgId: org,
          scopes: ['a'],
        }),
      ).to.equal(true);
      for (const call of updateOne.getCalls())
        expect((call.args[0] as unknown as { status: unknown }).status).to.equal(AgentRegistrationStatus.PENDING);
      const claimed = (updateOne.thirdCall.args[1] as unknown as { $set: Record<string, unknown> }).$set;
      expect(String(claimed.claimedUserId)).to.equal(user);
      expect(claimed.approvedScopes).to.deep.equal(['a']);

      const purgeAt = new Date();
      const fou = sinon.stub(OAuthAgentRegistration, 'findOneAndUpdate').resolves(null as never);
      expect(await repo.consumeAgentRegistration(reg, purgeAt)).to.equal(null);
      expect((fou.firstCall.args[0] as unknown as { status: unknown }).status).to.equal(AgentRegistrationStatus.CLAIMED);
    });

    it('records polls and failed attempts; enough failures expire it', async () => {
      const updateOne = sinon.stub(OAuthAgentRegistration, 'updateOne').resolves({} as never);
      const at = new Date();
      await repo.recordAgentPoll(id(), at);
      await repo.recordAgentFailedAttempt(id(), 5);
      expect(updateOne.firstCall.args[1]).to.deep.equal({ $set: { lastPolledAt: at } });
      const pipeline = updateOne.secondCall.args[1] as unknown as Array<{ $set: { status: { $cond: unknown[] } } }>;
      expect(pipeline[0]?.$set.status.$cond[1]).to.equal(AgentRegistrationStatus.EXPIRED);
    });

    it('lists and revokes only claimed or consumed registrations', async () => {
      const sort = sinon.stub().resolves([row]);
      const find = sinon.stub(OAuthAgentRegistration, 'find').returns({ sort } as never);
      const user = id();
      expect(await repo.listAgentRegistrationsForUser(user)).to.have.length(1);
      expect(await repo.listAgentRegistrationsForUser('bad')).to.deep.equal([]);
      expect(find.callCount).to.equal(1);
      expect((filterOf(find) as { status: { $in: unknown[] } }).status.$in).to.deep.equal(LIVE);

      const updateOne = sinon.stub(OAuthAgentRegistration, 'updateOne').resolves({ modifiedCount: 1 } as never);
      expect(await repo.revokeAgentRegistration(id(), user)).to.equal(true);
      expect(await repo.revokeAgentRegistration('bad')).to.equal(false);
      expect(await repo.revokeAgentRegistration(id(), 'bad')).to.equal(false);
      expect(updateOne.callCount).to.equal(1);
      expect(String((filterOf(updateOne) as { claimedUserId: unknown }).claimedUserId)).to.equal(user);

      const updateMany = sinon.stub(OAuthAgentRegistration, 'updateMany').resolves({} as never);
      await repo.revokeAgentRegistrationsForUser(user);
      await repo.revokeAllAgentRegistrations();
      for (const call of updateMany.getCalls()) {
        expect((call.args[0] as unknown as { status: { $in: unknown[] } }).status.$in).to.deep.equal(LIVE);
        expect(call.args[1]).to.deep.equal({ $set: { status: AgentRegistrationStatus.REVOKED } });
      }
      expect(String((updateMany.firstCall.args[0] as unknown as { claimedUserId: unknown }).claimedUserId)).to.equal(user);
      expect(updateMany.secondCall.args[0]).to.not.have.property('claimedUserId');
    });
  });
});
