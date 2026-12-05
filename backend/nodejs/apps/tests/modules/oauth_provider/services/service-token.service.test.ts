import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import mongoose from 'mongoose';
import {
  ServiceTokenService,
  SERVICE_TOKEN_DENIED_SCOPES,
  SERVICE_TOKEN_DEFAULT_EXPIRY_DAYS,
  SERVICE_TOKEN_MAX_EXPIRY_DAYS,
  SERVICE_TOKEN_LIST_LIMIT,
  SERVICE_TOKEN_MAX_ACTIVE,
} from '../../../../src/modules/oauth_provider/services/service-token.service';
import { Users } from '../../../../src/modules/user_management/schema/users.schema';
import { OAuthApp } from '../../../../src/modules/oauth_provider/schema/oauth.app.schema';
import { SERVICE_TOKEN_PREFIX } from '../../../../src/modules/oauth_provider/constants/constants';
import { createSnakeCaseLogKeyGuard } from '../../../helpers/mock-logger';

const MCP_SCOPES = [
  'openid',
  'kb:read',
  'semantic:write',
  'conversation:chat',
  'user:read',
  'agent:execute',
];

// Every logger a test builds, for the snake_case check after it.
const madeLoggers: Record<'info' | 'debug' | 'warn' | 'error', sinon.SinonStub>[] = [];

function makeService(overrides: { mcpScopes?: string[] } = {}) {
  const logger = {
    info: sinon.stub(),
    debug: sinon.stub(),
    warn: sinon.stub(),
    error: sinon.stub(),
  };
  madeLoggers.push(logger);
  const encryption = { encrypt: sinon.stub().returns('encrypted') };
  const config = {
    getMcpScopes: sinon.stub().resolves(overrides.mcpScopes ?? MCP_SCOPES),
  };
  const tokens = {
    generateTokens: sinon.stub().resolves({
      accessToken: 'header.payload.signature',
      accessTokenId: 'token-id-1',
    }),
    listAccessTokensForUser: sinon.stub().resolves([]),
    revokeAccessTokenById: sinon.stub().resolves(true),
    revokeAllTokensForUser: sinon.stub().resolves(),
    revokeEveryTokenForUser: sinon.stub().resolves(),
    revokeAllTokensForApp: sinon.stub().resolves(),
    countActiveAccessTokensForUser: sinon.stub().resolves(0),
    revokeDelegatedTokensForActor: sinon.stub().resolves(0),
    setAccessTokenKnowledgeLimit: sinon.stub().resolves(null),
  };
  const scopeValidator = { validateScopesForApp: sinon.stub() };
  const delegations = {
    revokeAllForServiceAccount: sinon.stub().resolves(),
  };
  return {
    service: new ServiceTokenService(
      logger as any,
      encryption as any,
      config as any,
      tokens as any,
      scopeValidator as any,
      delegations as any,
    ),
    logger,
    tokens,
    scopeValidator,
    delegations,
  };
}

function stubServiceAccount(doc: Record<string, unknown> | null) {
  return sinon.stub(Users, 'findOne').returns({
    select: sinon.stub().returns({
      lean: sinon.stub().returns({ exec: sinon.stub().resolves(doc) }),
    }),
  } as any);
}

describe('ServiceTokenService', () => {
  const orgId = new mongoose.Types.ObjectId().toString();
  const adminId = new mongoose.Types.ObjectId().toString();
  const accountId = new mongoose.Types.ObjectId().toString();

  const snakeCaseKeys = createSnakeCaseLogKeyGuard();
  after(() => snakeCaseKeys.report());
  afterEach(function () {
    snakeCaseKeys.check(this, ...madeLoggers.splice(0));
    sinon.restore();
  });

  describe('getAvailableScopes', () => {
    it('offers the instance scopes without the ones version one refuses', async () => {
      const { service } = makeService();
      const scopes = await service.getAvailableScopes();

      expect(scopes).to.include('kb:read');
      expect(scopes).to.not.include('agent:execute');
    });

    it('keeps semantic:write, which is what running a search requires', async () => {
      // Named "write", but it is a read operation. Filtering scopes by the
      // word in their name would remove reading and leave writing alone.
      const { service } = makeService();
      expect(await service.getAvailableScopes()).to.include('semantic:write');
      expect(SERVICE_TOKEN_DENIED_SCOPES).to.not.include('semantic:write');
    });
  });

  describe('createToken', () => {
    beforeEach(() => {
      stubServiceAccount({ fullName: 'Nightly sync', isDisabled: false });
      sinon.stub(OAuthApp, 'findOne').resolves({ clientId: 'x' } as any);
    });

    it('refuses an empty scope list instead of granting everything', async () => {
      const { service } = makeService();
      try {
        await service.createToken(orgId, adminId, {
          serviceAccountId: accountId,
          name: 'nightly',
          scopes: [],
        });
        expect.fail('expected an empty scope list to be refused');
      } catch (error) {
        expect((error as Error).message).to.contain('at least one scope');
      }
    });

    it('refuses agent:execute, which is what makes version one read-only', async () => {
      const { service } = makeService();
      try {
        await service.createToken(orgId, adminId, {
          serviceAccountId: accountId,
          name: 'nightly',
          scopes: ['kb:read', 'agent:execute'],
        });
        expect.fail('expected agent:execute to be refused');
      } catch (error) {
        expect((error as Error).message).to.contain('read-only');
      }
    });

    it('refuses a scope the instance does not allow', async () => {
      const { service } = makeService();
      try {
        await service.createToken(orgId, adminId, {
          serviceAccountId: accountId,
          name: 'nightly',
          scopes: ['kb:read', 'made:up'],
        });
        expect.fail('expected an unknown scope to be refused');
      } catch (error) {
        expect((error as Error).message).to.contain('made:up');
      }
    });

    it('issues the token to the service account, not to the admin minting it', async () => {
      const { service, tokens } = makeService();
      await service.createToken(orgId, adminId, {
        serviceAccountId: accountId,
        name: 'nightly',
        scopes: ['kb:read'],
      });

      const args = tokens.generateTokens.firstCall.args;
      expect(args[1]).to.equal(accountId);
      expect(args[1]).to.not.equal(adminId);
    });

    it('marks the token with its own prefix, not the personal one', async () => {
      const { service } = makeService();
      const token = await service.createToken(orgId, adminId, {
        serviceAccountId: accountId,
        name: 'nightly',
        scopes: ['kb:read'],
      });

      expect(token.accessToken.startsWith(SERVICE_TOKEN_PREFIX)).to.equal(true);
      expect(token.accessToken.startsWith('phpat_')).to.equal(false);
    });

    it('defaults to 90 days and refuses more than a year', async () => {
      const { service, tokens } = makeService();
      await service.createToken(orgId, adminId, {
        serviceAccountId: accountId,
        name: 'nightly',
        scopes: ['kb:read'],
      });
      expect(
        tokens.generateTokens.firstCall.args[7]
          .accessTokenLifetimeOverrideSeconds,
      ).to.equal(SERVICE_TOKEN_DEFAULT_EXPIRY_DAYS * 86400);

      try {
        await service.createToken(orgId, adminId, {
          serviceAccountId: accountId,
          name: 'nightly',
          scopes: ['kb:read'],
          expiryDays: SERVICE_TOKEN_MAX_EXPIRY_DAYS + 1,
        });
        expect.fail('expected an over-long expiry to be refused');
      } catch (error) {
        expect((error as Error).message).to.contain('cannot exceed');
      }
    });

    it('takes any whole number of days in between, not only the presets', async () => {
      // The token screen offers a custom lifetime; the token must live exactly
      // that long, since its signed expiry is what ends it.
      const { service, tokens } = makeService();
      for (const days of [1, 7, 45, SERVICE_TOKEN_MAX_EXPIRY_DAYS]) {
        await service.createToken(orgId, adminId, {
          serviceAccountId: accountId,
          name: 'nightly',
          scopes: ['kb:read'],
          expiryDays: days,
        });
        expect(
          tokens.generateTokens.lastCall.args[7].accessTokenLifetimeOverrideSeconds,
        ).to.equal(days * 86400);
      }
    });
  });

  describe('what a token can see', () => {
    const limit = { apps: ['3f1c2a4e-9b7d-4c1a-8e2f-5a6b7c8d9e0f'], recordGroups: [], records: [] };

    beforeEach(() => {
      stubServiceAccount({ fullName: 'Nightly sync', isDisabled: false });
      sinon.stub(OAuthApp, 'findOne').resolves({ clientId: 'x' } as any);
    });

    it('mints a limited token with the limit it was given, and returns it', async () => {
      const { service, tokens } = makeService();
      const token = await service.createToken(orgId, adminId, {
        serviceAccountId: accountId,
        name: 'nightly',
        scopes: ['kb:read'],
        knowledgeLimit: limit,
      });

      expect(tokens.generateTokens.firstCall.args[7].knowledgeLimit).to.deep.equal(limit);
      expect(token.knowledgeLimit).to.deep.equal(limit);
    });

    it('mints an unlimited token when no limit is given, as before', async () => {
      const { service, tokens } = makeService();
      const token = await service.createToken(orgId, adminId, {
        serviceAccountId: accountId,
        name: 'nightly',
        scopes: ['kb:read'],
      });

      expect(tokens.generateTokens.firstCall.args[7].knowledgeLimit).to.equal(undefined);
      expect(token.knowledgeLimit).to.equal(undefined);
    });

    it('lists each token with its limit', async () => {
      const { service, tokens } = makeService();
      tokens.listAccessTokensForUser.resolves([
        { id: 't1', name: 'limited', scopes: ['kb:read'], createdAt: new Date(), expiresAt: new Date(), knowledgeLimit: limit },
        { id: 't2', name: 'open', scopes: ['kb:read'], createdAt: new Date(), expiresAt: new Date() },
      ]);

      const list = await service.listTokens(orgId, accountId);

      expect(list[0].knowledgeLimit).to.deep.equal(limit);
      expect(list[1].knowledgeLimit).to.equal(undefined);
    });

    it("changes a token's limit in place, on the service-token client and the account's own tokens only", async () => {
      const { service, tokens } = makeService();
      tokens.listAccessTokensForUser.resolves([
        { id: 't1', name: 'nightly', scopes: ['kb:read'], createdAt: new Date(), expiresAt: new Date() },
      ]);
      tokens.setAccessTokenKnowledgeLimit.resolves({
        id: 't1', name: 'nightly', scopes: ['kb:read'], createdAt: new Date(), expiresAt: new Date(), knowledgeLimit: limit,
      });

      const token = await service.updateKnowledgeLimit(orgId, accountId, 't1', limit);

      // Keyed by the account, so a delegated token (stored against the person
      // it speaks as) can never be reached from here.
      expect(tokens.setAccessTokenKnowledgeLimit.firstCall.args).to.deep.equal([
        't1', `svc-system:${orgId}`, accountId, limit,
      ]);
      expect(token).to.include({ id: 't1', serviceAccountId: accountId });
      expect(token.knowledgeLimit).to.deep.equal(limit);
    });

    it('lifts the limit with null', async () => {
      const { service, tokens } = makeService();
      tokens.listAccessTokensForUser.resolves([
        { id: 't1', name: 'nightly', scopes: ['kb:read'], createdAt: new Date(), expiresAt: new Date() },
      ]);
      tokens.setAccessTokenKnowledgeLimit.resolves({
        id: 't1', name: 'nightly', scopes: ['kb:read'], createdAt: new Date(), expiresAt: new Date(),
      });

      const token = await service.updateKnowledgeLimit(orgId, accountId, 't1', null);

      expect(tokens.setAccessTokenKnowledgeLimit.firstCall.args[3]).to.equal(null);
      expect(token.knowledgeLimit).to.equal(undefined);
    });

    describe('a token that is not one of the account\'s live tokens', () => {
      it('is not found before the limit is checked, and nothing is saved', async () => {
        const { service, tokens } = makeService();
        tokens.listAccessTokensForUser.resolves([
          { id: 't2', name: 'other', scopes: ['kb:read'], createdAt: new Date(), expiresAt: new Date() },
        ]);
        const assertAllowed = sinon.stub().rejects(new Error('limit refused'));

        let caught: unknown;
        try {
          await service.updateKnowledgeLimit(orgId, accountId, 't1', limit, assertAllowed);
        } catch (err) {
          caught = err;
        }

        expect(caught).to.have.property('statusCode', 404);
        expect(assertAllowed.called).to.equal(false);
        expect(tokens.setAccessTokenKnowledgeLimit.called).to.equal(false);
      });

      it("checks the limit as the account once the token is found, before saving", async () => {
        const { service, tokens } = makeService();
        tokens.listAccessTokensForUser.resolves([
          { id: 't1', name: 'nightly', scopes: ['kb:read'], createdAt: new Date(), expiresAt: new Date() },
        ]);
        tokens.setAccessTokenKnowledgeLimit.resolves({
          id: 't1', name: 'nightly', scopes: ['kb:read'], createdAt: new Date(), expiresAt: new Date(), knowledgeLimit: limit,
        });
        const assertAllowed = sinon.stub().resolves();

        await service.updateKnowledgeLimit(orgId, accountId, 't1', limit, assertAllowed);

        expect(assertAllowed.calledOnceWithExactly(accountId, limit)).to.equal(true);
        expect(assertAllowed.calledBefore(tokens.setAccessTokenKnowledgeLimit)).to.equal(true);
      });

      it('does not check a lifted limit', async () => {
        const { service, tokens } = makeService();
        tokens.listAccessTokensForUser.resolves([
          { id: 't1', name: 'nightly', scopes: ['kb:read'], createdAt: new Date(), expiresAt: new Date() },
        ]);
        tokens.setAccessTokenKnowledgeLimit.resolves({
          id: 't1', name: 'nightly', scopes: ['kb:read'], createdAt: new Date(), expiresAt: new Date(),
        });
        const assertAllowed = sinon.stub().resolves();

        await service.updateKnowledgeLimit(orgId, accountId, 't1', null, assertAllowed);

        expect(assertAllowed.called).to.equal(false);
      });
    });

    describe('tokens it was exchanged for', () => {
      const other = { apps: ['8a7b6c5d-4e3f-4a1b-9c8d-7e6f5a4b3c2d'], recordGroups: [], records: [] };
      const listed = (knowledgeLimit?: typeof limit) => [
        { id: 't1', name: 'nightly', scopes: ['kb:read'], createdAt: new Date(), expiresAt: new Date(), ...(knowledgeLimit ? { knowledgeLimit } : {}) },
      ];
      const saved = (knowledgeLimit: typeof limit | null) => ({
        id: 't1', name: 'nightly', scopes: ['kb:read'], createdAt: new Date(), expiresAt: new Date(),
        ...(knowledgeLimit ? { knowledgeLimit } : {}),
      });

      // A delegated token copied the limit when it was issued and is stored
      // against the person it acts as, so only revoking it makes a narrowing
      // hold before it expires.
      it('revokes them when a token that could see everything is limited', async () => {
        const { service, tokens } = makeService();
        tokens.listAccessTokensForUser.resolves(listed());
        tokens.setAccessTokenKnowledgeLimit.resolves(saved(limit));

        await service.updateKnowledgeLimit(orgId, accountId, 't1', limit);

        expect(tokens.revokeDelegatedTokensForActor.calledWithExactly(accountId)).to.equal(true);
      });

      it('revokes them before and after the write, and saves nothing when the first revocation fails', async () => {
        const { service, tokens } = makeService();
        tokens.listAccessTokensForUser.resolves(listed(limit));
        tokens.setAccessTokenKnowledgeLimit.resolves(saved(other));

        await service.updateKnowledgeLimit(orgId, accountId, 't1', other);

        expect(tokens.revokeDelegatedTokensForActor.calledTwice).to.equal(true);
        expect(tokens.revokeDelegatedTokensForActor.firstCall.calledBefore(tokens.setAccessTokenKnowledgeLimit.firstCall)).to.equal(true);
        expect(tokens.revokeDelegatedTokensForActor.secondCall.calledAfter(tokens.setAccessTokenKnowledgeLimit.firstCall)).to.equal(true);

        tokens.setAccessTokenKnowledgeLimit.resetHistory();
        tokens.revokeDelegatedTokensForActor.rejects(new Error('store unavailable'));
        try {
          await service.updateKnowledgeLimit(orgId, accountId, 't1', limit);
          expect.fail('expected the failed revocation to fail the change');
        } catch (error) {
          expect((error as Error).message).to.equal('store unavailable');
        }
        expect(tokens.setAccessTokenKnowledgeLimit.called).to.equal(false);
      });

      // Every change revokes: a comparison with the limit read before the
      // write would miss a concurrent change, and a retry must revoke again.
      it('revokes them when the limit is lifted or only gains items', async () => {
        const { service, tokens } = makeService();
        const wider = { ...limit, apps: [...limit.apps, ...other.apps] };
        tokens.listAccessTokensForUser.resolves(listed(limit));
        tokens.setAccessTokenKnowledgeLimit.resolves(saved(wider));

        await service.updateKnowledgeLimit(orgId, accountId, 't1', wider);
        await service.updateKnowledgeLimit(orgId, accountId, 't1', null);

        expect(tokens.revokeDelegatedTokensForActor.callCount).to.equal(4);
      });

      it('fails the change when the revocation after the write fails, and a retry revokes again', async () => {
        const { service, tokens } = makeService();
        tokens.listAccessTokensForUser.resolves(listed(limit));
        tokens.setAccessTokenKnowledgeLimit.resolves(saved(other));
        // The first sweep passes; one issued after it is caught only by the second, which fails.
        tokens.revokeDelegatedTokensForActor.onFirstCall().resolves(0);
        tokens.revokeDelegatedTokensForActor.onSecondCall().rejects(new Error('store unavailable'));

        try {
          await service.updateKnowledgeLimit(orgId, accountId, 't1', other);
          expect.fail('expected the failed revocation to fail the change');
        } catch (error) {
          expect((error as Error).message).to.equal('store unavailable');
        }
        expect(tokens.setAccessTokenKnowledgeLimit.calledOnce).to.equal(true);

        // The narrower limit is stored now; saving it again still sweeps twice.
        tokens.listAccessTokensForUser.resolves(listed(other));
        tokens.revokeDelegatedTokensForActor.resolves(1);
        await service.updateKnowledgeLimit(orgId, accountId, 't1', other);

        expect(tokens.revokeDelegatedTokensForActor.callCount).to.equal(4);
        expect(tokens.revokeDelegatedTokensForActor.lastCall.args).to.deep.equal([accountId]);
      });

      it('revokes them on a retry that saves the limit already stored', async () => {
        const { service, tokens } = makeService();
        tokens.listAccessTokensForUser.resolves(listed(limit));
        tokens.setAccessTokenKnowledgeLimit.resolves(saved(limit));

        await service.updateKnowledgeLimit(orgId, accountId, 't1', limit);

        expect(tokens.revokeDelegatedTokensForActor.calledTwice).to.equal(true);
      });

      it('revokes nothing when the token is not found', async () => {
        const { service, tokens } = makeService();
        try {
          await service.updateKnowledgeLimit(orgId, accountId, 't-unknown', limit);
          expect.fail('expected an unknown token to be refused');
        } catch (error) {
          expect((error as Error).message).to.equal('Service token not found');
        }
        expect(tokens.revokeDelegatedTokensForActor.called).to.equal(false);
      });
    });

    it('answers not found for a token the account does not hold, or one revoked or expired', async () => {
      const { service } = makeService();
      try {
        await service.updateKnowledgeLimit(orgId, accountId, 't-unknown', limit);
        expect.fail('expected an unknown token to be refused');
      } catch (error) {
        expect((error as Error).message).to.equal('Service token not found');
      }
    });
  });

  describe('changing what a token can see, on accounts that are not live', () => {
    const limit = { apps: ['3f1c2a4e-9b7d-4c1a-8e2f-5a6b7c8d9e0f'], recordGroups: [], records: [] };

    it('works while the account is disabled, like revoking', async () => {
      stubServiceAccount({ fullName: 'Old job', isDisabled: true });
      sinon.stub(OAuthApp, 'findOne').resolves({ clientId: 'x' } as any);
      const { service, tokens } = makeService();
      tokens.listAccessTokensForUser.resolves([
        { id: 't1', name: 'nightly', scopes: ['kb:read'], createdAt: new Date(), expiresAt: new Date() },
      ]);
      tokens.setAccessTokenKnowledgeLimit.resolves({
        id: 't1', name: 'nightly', scopes: ['kb:read'], createdAt: new Date(), expiresAt: new Date(), knowledgeLimit: limit,
      });

      const token = await service.updateKnowledgeLimit(orgId, accountId, 't1', limit);

      expect(token.knowledgeLimit).to.deep.equal(limit);
    });

    it('will not touch the tokens of a colleague passed as the account', async () => {
      // findOne is asked for a service account; a person is not one.
      stubServiceAccount(null);
      sinon.stub(OAuthApp, 'findOne').resolves({ clientId: 'x' } as any);
      const { service, tokens } = makeService();

      try {
        await service.updateKnowledgeLimit(orgId, accountId, 't1', null);
        expect.fail('expected a non-service account to be refused');
      } catch (error) {
        expect((error as Error).message).to.equal('Service account not found');
      }
      expect(tokens.setAccessTokenKnowledgeLimit.called).to.equal(false);
    });
  });

  describe('browsing the knowledge hub as an account', () => {
    it('names the account when it is one of the org\'s service accounts, even disabled', async () => {
      stubServiceAccount({ fullName: 'Old job', isDisabled: true });
      const { service } = makeService();

      expect(await service.findAccountToBrowseAs(orgId, accountId)).to.equal(accountId);
    });

    it('refuses anyone who is not a service account', async () => {
      stubServiceAccount(null);
      const { service } = makeService();
      try {
        await service.findAccountToBrowseAs(orgId, accountId);
        expect.fail('expected a person to be refused');
      } catch (error) {
        expect((error as Error).message).to.equal('Service account not found');
      }
    });

    it('refuses an id that is not one', async () => {
      const { service } = makeService();
      try {
        await service.findAccountToBrowseAs(orgId, 'not-an-id');
        expect.fail('expected a malformed id to be refused');
      } catch (error) {
        expect((error as Error).message).to.equal('Service account not found');
      }
    });
  });

  describe('the number of live tokens is bounded', () => {
    it('refuses a token that takes the account over the cap, and revokes it', async () => {
      // The count happens after the token exists, so two racing requests
      // cannot both see room. Whichever sees itself over withdraws, and the
      // token it withdraws is revoked rather than merely left unreported.
      stubServiceAccount({ fullName: 'Nightly sync', isDisabled: false });
      sinon.stub(OAuthApp, 'findOne').resolves({ clientId: 'x' } as any);
      const { service, tokens } = makeService();
      tokens.countActiveAccessTokensForUser.resolves(
        SERVICE_TOKEN_MAX_ACTIVE + 1,
      );

      try {
        await service.createToken(orgId, adminId, {
          serviceAccountId: accountId,
          name: 'one too many',
          scopes: ['kb:read'],
        });
        expect.fail('expected the cap to be enforced');
      } catch (error) {
        expect((error as Error).message).to.contain('already holds');
      }
      expect(tokens.revokeAccessTokenById.calledOnce).to.equal(true);
      expect(tokens.revokeAccessTokenById.firstCall.args[0]).to.equal(
        'token-id-1',
      );
    });

    it('allows the token that lands exactly on the cap', async () => {
      stubServiceAccount({ fullName: 'Nightly sync', isDisabled: false });
      sinon.stub(OAuthApp, 'findOne').resolves({ clientId: 'x' } as any);
      const { service, tokens } = makeService();
      tokens.countActiveAccessTokensForUser.resolves(SERVICE_TOKEN_MAX_ACTIVE);

      const token = await service.createToken(orgId, adminId, {
        serviceAccountId: accountId,
        name: 'the fiftieth',
        scopes: ['kb:read'],
      });

      expect(token.accessToken).to.be.a('string');
      expect(tokens.revokeAccessTokenById.called).to.equal(false);
    });

    it('stays well under the number the list can return', () => {
      expect(SERVICE_TOKEN_MAX_ACTIVE).to.be.lessThan(SERVICE_TOKEN_LIST_LIMIT);
    });
  });

  describe('listTokens', () => {
    it('asks for every token, not the first page', async () => {
      // This list is what an administrator revokes from. A token missing from
      // it is a credential nobody can switch off.
      stubServiceAccount({ fullName: 'Nightly sync', isDisabled: false });
      sinon.stub(OAuthApp, 'findOne').resolves({ clientId: 'x' } as any);
      const { service, tokens } = makeService();

      await service.listTokens(orgId, accountId);

      expect(tokens.listAccessTokensForUser.calledOnce).to.equal(true);
      expect(tokens.listAccessTokensForUser.firstCall.args[2]).to.equal(
        SERVICE_TOKEN_LIST_LIMIT,
      );
    });
  });

  describe('revokeAllForServiceAccount', () => {
    it('revokes everything the account holds, without caring that it is gone', async () => {
      // Called when an account is deleted and again if it is restored, so it
      // deliberately does not require the account to exist or be enabled.
      const { service, tokens } = makeService();
      sinon.stub(OAuthApp, 'find').returns({
        select: () => ({ lean: () => ({ exec: async () => [] }) }),
      } as any);

      await service.revokeAllForServiceAccount(orgId, accountId);

      expect(tokens.revokeEveryTokenForUser.calledOnce).to.equal(true);
      expect(tokens.revokeEveryTokenForUser.firstCall.args[0]).to.equal(
        accountId,
      );
    });

    it('logs how many acting clients and delegated tokens it reached, as numbers', async () => {
      const { service, tokens, logger } = makeService();
      sinon.stub(OAuthApp, 'find').returns({
        select: () => ({
          lean: () => ({
            exec: async () => [{ clientId: 'app-a' }, { clientId: 'app-b' }],
          }),
        }),
      } as any);
      tokens.revokeDelegatedTokensForActor.resolves(4);

      await service.revokeAllForServiceAccount(orgId, accountId);

      expect(logger.info.args).to.deep.equal([
        [
          'Revoked every token held by a service account',
          {
            org_id: orgId,
            service_account_id: accountId,
            acting_client_count: 2,
            delegated_tokens_revoked: 4,
          },
        ],
      ]);
    });

    it('reaches client_credentials tokens, which are stored against no user at all', async () => {
      // Those are minted with no userId — the identity is resolved per
      // request from the application's tokenIdentityUserId — so revoking by
      // user misses them entirely while they go on authenticating as this
      // account. Restoring the name would otherwise bring them back to life.
      const { service, tokens } = makeService();
      sinon.stub(OAuthApp, 'find').returns({
        select: () => ({
          lean: () => ({
            exec: async () => [{ clientId: 'app-a' }, { clientId: 'app-b' }],
          }),
        }),
      } as any);

      await service.revokeAllForServiceAccount(orgId, accountId);

      expect(tokens.revokeAllTokensForApp.callCount).to.equal(2);
      expect(
        tokens.revokeAllTokensForApp.getCalls().map((c: any) => c.args[0]),
      ).to.deep.equal(['app-a', 'app-b']);
    });

    it('reaches tokens issued under other clients, not just the service-token app', async () => {
      // A credential stored under pat-system: or an app's own clientId is
      // still one this identity holds. Restoring the account reuses the
      // record, so anything left alive would start working for whoever
      // reused the name.
      const { service, tokens } = makeService();
      sinon.stub(OAuthApp, 'find').returns({
        select: () => ({ lean: () => ({ exec: async () => [] }) }),
      } as any);

      await service.revokeAllForServiceAccount(orgId, accountId);

      expect(tokens.revokeEveryTokenForUser.calledOnce).to.equal(true);
      // Keyed on the user alone: no clientId narrows it.
      expect(tokens.revokeEveryTokenForUser.firstCall.args).to.have.length(1);
      expect(tokens.revokeAllTokensForUser.called).to.equal(false);
    });
  });

  describe('revokeDelegatedTokensForServiceAccount', () => {
    it('logs how many delegated tokens it revoked, with snake_case ids', async () => {
      const { service, tokens, logger } = makeService();
      tokens.revokeDelegatedTokensForActor.resolves(3);

      await service.revokeDelegatedTokensForServiceAccount(orgId, accountId);

      expect(tokens.revokeDelegatedTokensForActor.firstCall.args).to.deep.equal([accountId]);
      expect(logger.info.args).to.deep.equal([
        [
          'Revoked a service account’s delegated tokens',
          { org_id: orgId, service_account_id: accountId, revoked: 3 },
        ],
      ]);
    });

    it('logs nothing when the account held no delegated tokens', async () => {
      const { service, logger } = makeService();

      await service.revokeDelegatedTokensForServiceAccount(orgId, accountId);

      expect(logger.info.called).to.equal(false);
    });
  });

  describe('the target must be a service account', () => {
    it('will not mint a token that authenticates as a colleague', async () => {
      const { service } = makeService();
      // A human's id finds nothing, because kind is part of the query.
      const findOne = stubServiceAccount(null);

      try {
        await service.createToken(orgId, adminId, {
          serviceAccountId: accountId,
          name: 'nightly',
          scopes: ['kb:read'],
        });
        expect.fail('expected a non-service account to be refused');
      } catch (error) {
        expect((error as Error).message).to.equal('Service account not found');
      }
      expect(findOne.firstCall.args[0]).to.include({
        kind: 'service',
        orgId,
        isDeleted: false,
      });
    });

    it('refuses to mint for a disabled account, but still lists its tokens', async () => {
      stubServiceAccount({ fullName: 'Old job', isDisabled: true });
      sinon.stub(OAuthApp, 'findOne').resolves({ clientId: 'x' } as any);

      const minting = makeService();
      try {
        await minting.service.createToken(orgId, adminId, {
          serviceAccountId: accountId,
          name: 'nightly',
          scopes: ['kb:read'],
        });
        expect.fail('expected minting for a disabled account to be refused');
      } catch (error) {
        expect((error as Error).message).to.contain('disabled');
      }

      // Listing has to keep working, or an admin who just disabled an account
      // could not see the tokens it still holds in order to revoke them.
      const listing = makeService();
      expect(await listing.service.listTokens(orgId, accountId)).to.deep.equal(
        [],
      );
    });
  });
});
