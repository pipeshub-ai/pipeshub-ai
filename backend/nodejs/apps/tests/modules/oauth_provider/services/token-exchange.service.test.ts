import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import mongoose from 'mongoose';
import {
  TokenExchangeService,
  DELEGATED_TOKEN_LIFETIME_SECONDS,
  ACCESS_TOKEN_TYPE,
} from '../../../../src/modules/oauth_provider/services/token-exchange.service';
import { setOrgRepository } from '../../../../src/libs/repositories/org';
import { Users } from '../../../../src/modules/user_management/schema/users.schema';
import { OAuthApp } from '../../../../src/modules/oauth_provider/schema/oauth.app.schema';
import { SERVICE_TOKEN_PREFIX } from '../../../../src/modules/oauth_provider/constants/constants';
import { InvalidTokenError } from '../../../../src/libs/errors/oauth.errors';
import { getCurrentOrgId } from '../../../../src/libs/context/orgContext';
import { createSnakeCaseLogKeyGuard } from '../../../helpers/mock-logger';

const orgId = new mongoose.Types.ObjectId().toString();
const serviceAccountId = new mongoose.Types.ObjectId().toString();
const subjectId = new mongoose.Types.ObjectId().toString();

/** A verified service-token payload, as verifyAccessToken would return it. */
function servicePayload(overrides: Record<string, unknown> = {}) {
  return {
    userId: serviceAccountId,
    orgId,
    client_id: `svc-system:${orgId}`,
    scope: 'kb:read semantic:write',
    tokenType: 'oauth',
    jti: 'jti-1',
    iss: 'http://localhost:3000',
    exp: 0,
    iat: 0,
    ...overrides,
  };
}

// Every logger a test builds, for the snake_case check after it.
const madeLoggers: Record<'info' | 'debug' | 'warn' | 'error', sinon.SinonStub>[] = [];

function makeService(
  overrides: {
    payload?: Record<string, unknown> | null;
    account?: Record<string, unknown> | null;
    subjectOk?: boolean;
    refusedReason?: string;
    allowed?: boolean;
  } = {},
) {
  const logger = {
    info: sinon.stub(),
    debug: sinon.stub(),
    warn: sinon.stub(),
    error: sinon.stub(),
  };
  madeLoggers.push(logger);
  const tokens = {
    verifyAccessToken:
      overrides.payload === null
        ? sinon.stub().rejects(new InvalidTokenError('bad token'))
        : sinon.stub().resolves(overrides.payload ?? servicePayload()),
    generateTokens: sinon.stub().resolves({
      accessToken: 'header.payload.signature',
      accessTokenId: new mongoose.Types.ObjectId().toString(),
      jti: 'issued-jti',
      tokenType: 'Bearer',
      expiresIn: DELEGATED_TOKEN_LIFETIME_SECONDS,
      scope: 'kb:read semantic:write',
    }),
    revokeToken: sinon.stub().resolves(true),
  };
  const delegations = {
    resolveSubject: sinon.stub().resolves(
      overrides.subjectOk === false
        ? { ok: false, refusedReason: overrides.refusedReason ?? 'subject_not_found' }
        : {
            ok: true,
            userId: subjectId,
            email: 'person@example.com',
            fullName: 'A Person',
          },
    ),
    isDelegationAllowed: sinon.stub().resolves(overrides.allowed !== false),
    recordEvent: sinon.stub().resolves(),
  };

  // The service account behind the token, looked up to confirm it is live.
  sinon.stub(Users, 'findOne').returns({
    select: () => ({
      lean: () => ({
        exec: async () =>
          overrides.account === undefined
            ? { isDisabled: false }
            : overrides.account,
      }),
    }),
  } as any);
  sinon
    .stub(OAuthApp, 'findOne')
    .returns({ exec: async () => ({ clientId: `svc-system:${orgId}` }) } as any);

  return {
    // Built with the exchange offered. The exchange logic is the same
    // either way; only whether it is offered differs, and that has its
    // own test.
    service: new TokenExchangeService(
      logger as any,
      tokens as any,
      delegations as any,
      true,
    ),
    logger,
    tokens,
    delegations,
  };
}

async function expectRefusal(
  run: () => Promise<unknown>,
  expected: { oauthError?: string; contains?: string },
): Promise<Error> {
  try {
    await run();
  } catch (error) {
    const err = error as Error & { oauthError?: string };
    if (expected.oauthError !== undefined) {
      expect(err.oauthError).to.equal(expected.oauthError);
    }
    if (expected.contains !== undefined) {
      expect(err.message).to.contain(expected.contains);
    }
    return err;
  }
  throw new Error('expected the exchange to be refused');
}

describe('TokenExchangeService', () => {
  const snakeCaseKeys = createSnakeCaseLogKeyGuard();
  after(() => snakeCaseKeys.report());
  afterEach(function () {
    snakeCaseKeys.check(this, ...madeLoggers.splice(0));
    sinon.restore();
  });

  describe('what may be exchanged', () => {
    it('issues a token that speaks as the person, not the service account', async () => {
      const { service, tokens } = makeService();

      const response = await service.exchange({
        subjectToken: 'phsvc_abc',
        requestedSubject: 'person@example.com',
      });

      // The second argument to generateTokens is the userId on the token.
      // This is the whole design: downstream checks read that claim, so the
      // delegated token has to name the person for anything to work.
      expect(tokens.generateTokens.firstCall.args[1]).to.equal(subjectId);
      expect(response.access_token).to.contain(SERVICE_TOKEN_PREFIX);
      expect(response.issued_token_type).to.equal(ACCESS_TOKEN_TYPE);
    });

    // PostgreSQL refuses a read or write with no organisation bound, and this endpoint has no session to bind one.
    it("runs every read and write after the token check in the token's organisation", async () => {
      for (const allowed of [true, false]) {
        const { service, tokens, delegations } = makeService({ allowed });
        const orgs: Record<string, string | undefined> = {};
        for (const [name, stub] of Object.entries({
          ...delegations,
          generateTokens: tokens.generateTokens,
          account: Users.findOne,
          app: OAuthApp.findOne,
        })) {
          const answer = (stub as unknown as sinon.SinonStub)();
          (stub as unknown as sinon.SinonStub).callsFake(() => {
            orgs[name] = getCurrentOrgId();
            return answer;
          });
        }
        await service
          .exchange({ subjectToken: 'phsvc_abc', requestedSubject: 'person@example.com' })
          .catch(() => undefined);

        expect(orgs).to.deep.equal({
          account: orgId,
          resolveSubject: orgId,
          isDelegationAllowed: orgId,
          recordEvent: orgId,
          ...(allowed && { app: orgId, generateTokens: orgId }),
        });
        expect(getCurrentOrgId()).to.equal(undefined);
        sinon.restore();
      }
    });

    it('records the service account as the actor on the issued token', async () => {
      const { service, tokens } = makeService();
      await service.exchange({
        subjectToken: 'phsvc_abc',
        requestedSubject: 'person@example.com',
      });

      const opts = tokens.generateTokens.firstCall.args[7];
      expect(opts.actorUserId).to.equal(serviceAccountId);
    });

    it("keeps the service token's limit on the delegated token, so exchanging cannot shed it", async () => {
      const limit = { apps: ['a'], recordGroups: [], records: [] };
      const { service, tokens } = makeService({ payload: servicePayload({ knowledgeLimit: limit }) });
      await service.exchange({
        subjectToken: 'phsvc_abc',
        requestedSubject: 'person@example.com',
      });

      expect(tokens.generateTokens.firstCall.args[7].knowledgeLimit).to.deep.equal(limit);
    });

    it('revokes the issued token and refuses when the limit changed during the exchange', async () => {
      const limit = { apps: ['a'], recordGroups: [], records: [] };
      const { service, tokens } = makeService({ payload: servicePayload() });
      // Read again once the row is written: narrowed meanwhile.
      tokens.verifyAccessToken.onSecondCall().resolves(servicePayload({ knowledgeLimit: limit }));

      await expectRefusal(
        () => service.exchange({ subjectToken: 'phsvc_abc', requestedSubject: 'person@example.com' }),
        { oauthError: 'invalid_grant', contains: 'Exchange it again' },
      );
      expect(tokens.revokeToken.calledOnce).to.equal(true);
      expect(tokens.revokeToken.firstCall.args[0]).to.equal('header.payload.signature');
      expect(tokens.verifyAccessToken.secondCall.calledAfter(tokens.generateTokens.firstCall)).to.equal(true);
    });

    it('revokes the issued token and passes on a store failure in the second read', async () => {
      const { service, tokens } = makeService({ payload: servicePayload() });
      const outage = new Error('store unavailable');
      tokens.verifyAccessToken.onSecondCall().rejects(outage);

      const err = await expectRefusal(
        () => service.exchange({ subjectToken: 'phsvc_abc', requestedSubject: 'person@example.com' }),
        {},
      );

      expect(err).to.equal(outage);
      expect(tokens.revokeToken.calledOnce).to.equal(true);
    });

    it('refuses with invalid_grant when the service token was revoked meanwhile', async () => {
      const { service, tokens } = makeService({ payload: servicePayload() });
      tokens.verifyAccessToken.onSecondCall().rejects(new InvalidTokenError('Token has been revoked'));

      await expectRefusal(
        () => service.exchange({ subjectToken: 'phsvc_abc', requestedSubject: 'person@example.com' }),
        { oauthError: 'invalid_grant' },
      );
      expect(tokens.revokeToken.calledOnce).to.equal(true);
    });

    it('keeps the issued token when the limit is unchanged or only widened', async () => {
      const limit = { apps: ['a'], recordGroups: [], records: [] };
      const { service, tokens } = makeService({ payload: servicePayload({ knowledgeLimit: limit }) });
      tokens.verifyAccessToken.onSecondCall().resolves(servicePayload());

      await service.exchange({ subjectToken: 'phsvc_abc', requestedSubject: 'person@example.com' });

      expect(tokens.revokeToken.called).to.equal(false);
    });

    it('leaves the delegated token unlimited when the service token is', async () => {
      const { service, tokens } = makeService();
      await service.exchange({
        subjectToken: 'phsvc_abc',
        requestedSubject: 'person@example.com',
      });

      expect(tokens.generateTokens.firstCall.args[7].knowledgeLimit).to.equal(undefined);
    });

    it('gives the token minutes, not days', async () => {
      const { service, tokens } = makeService();
      await service.exchange({
        subjectToken: 'phsvc_abc',
        requestedSubject: 'person@example.com',
      });

      const opts = tokens.generateTokens.firstCall.args[7];
      expect(opts.accessTokenLifetimeOverrideSeconds).to.equal(
        DELEGATED_TOKEN_LIFETIME_SECONDS,
      );
      expect(DELEGATED_TOKEN_LIFETIME_SECONDS).to.be.at.most(900);
    });

    it('never asks for a refresh token', async () => {
      const { service, tokens } = makeService();
      await service.exchange({
        subjectToken: 'phsvc_abc',
        requestedSubject: 'person@example.com',
      });
      expect(tokens.generateTokens.firstCall.args[4]).to.equal(false);
    });

    it('refuses a personal access token', async () => {
      // A PAT already speaks as its owner. Exchanging one would let any
      // employee act as a colleague, which is not delegation but impersonation.
      const { service } = makeService({
        payload: servicePayload({ client_id: `pat-system:${orgId}` }),
      });

      await expectRefusal(
        () =>
          service.exchange({
            subjectToken: 'phpat_abc',
            requestedSubject: 'person@example.com',
          }),
        { oauthError: 'invalid_grant', contains: 'Only a service token' },
      );
    });

    it('refuses a token that is itself delegated, so delegation cannot chain', async () => {
      // A delegated token is minted against the same client as the service
      // token it came from, so the client check alone does not separate them.
      const { service } = makeService({
        payload: servicePayload({ act: { sub: serviceAccountId } }),
      });

      await expectRefusal(
        () =>
          service.exchange({
            subjectToken: 'phsvc_delegated',
            requestedSubject: 'person@example.com',
          }),
        { oauthError: 'invalid_grant', contains: 'cannot be exchanged again' },
      );
    });

    it('refuses a token whose service account has been disabled', async () => {
      const { service } = makeService({ account: { isDisabled: true } });

      await expectRefusal(
        () =>
          service.exchange({
            subjectToken: 'phsvc_abc',
            requestedSubject: 'person@example.com',
          }),
        { oauthError: 'invalid_grant', contains: 'disabled' },
      );
    });

    it('refuses a token whose organisation was removed, and mints nothing', async () => {
      setOrgRepository({ isActive: async () => false } as never);
      try {
        const { service, tokens } = makeService();
        await expectRefusal(
          () => service.exchange({ subjectToken: 'phsvc_abc', requestedSubject: 'person@example.com' }),
          { oauthError: 'invalid_grant', contains: 'subject token is not valid' },
        );
        expect(tokens.generateTokens.called).to.equal(false);
      } finally {
        setOrgRepository();
      }
    });

    it('refuses a token whose service account is gone', async () => {
      const { service } = makeService({ account: null });

      await expectRefusal(
        () =>
          service.exchange({
            subjectToken: 'phsvc_abc',
            requestedSubject: 'person@example.com',
          }),
        { oauthError: 'invalid_grant' },
      );
    });

    it('records the attempt when the service account is disabled', async () => {
      // Worth having in the log: a disabled account whose credential is still
      // being used is either automation nobody switched off or a token
      // somebody kept.
      const { service, delegations } = makeService({
        account: { isDisabled: true },
      });

      await expectRefusal(
        () =>
          service.exchange({
            subjectToken: 'phsvc_abc',
            requestedSubject: 'person@example.com',
          }),
        { oauthError: 'invalid_grant' },
      );

      expect(delegations.recordEvent.calledOnce).to.equal(true);
      expect(delegations.recordEvent.firstCall.args[0].refusedReason).to.equal(
        'service_account_disabled',
      );
    });

    it('records the attempt when the service account is gone', async () => {
      const { service, delegations } = makeService({ account: null });

      await expectRefusal(
        () =>
          service.exchange({
            subjectToken: 'phsvc_abc',
            requestedSubject: 'person@example.com',
          }),
        { oauthError: 'invalid_grant' },
      );

      expect(delegations.recordEvent.firstCall.args[0].refusedReason).to.equal(
        'service_account_not_found',
      );
    });

    it('writes nothing for a token that does not verify', async () => {
      // There is nobody to write it about. A row here would let an
      // unauthenticated caller put entries in an organisation's audit trail.
      const { service, delegations } = makeService({ payload: null });

      await expectRefusal(
        () =>
          service.exchange({
            subjectToken: 'nonsense',
            requestedSubject: 'person@example.com',
          }),
        { oauthError: 'invalid_grant' },
      );

      expect(delegations.recordEvent.called).to.equal(false);
    });

    it('writes nothing for a personal access token either', async () => {
      const { service, delegations } = makeService({
        payload: servicePayload({ client_id: `pat-system:${orgId}` }),
      });

      await expectRefusal(
        () =>
          service.exchange({
            subjectToken: 'phpat_abc',
            requestedSubject: 'person@example.com',
          }),
        { oauthError: 'invalid_grant' },
      );

      expect(delegations.recordEvent.called).to.equal(false);
    });

    it('refuses an unverifiable token', async () => {
      const { service } = makeService({ payload: null });

      await expectRefusal(
        () =>
          service.exchange({
            subjectToken: 'nonsense',
            requestedSubject: 'person@example.com',
          }),
        { oauthError: 'invalid_grant', contains: 'not valid' },
      );
    });

    it('passes on a store failure while checking the service token, and mints nothing', async () => {
      const { service, tokens, delegations } = makeService();
      const outage = new Error('store unavailable');
      tokens.verifyAccessToken.rejects(outage);

      const error = await expectRefusal(
        () => service.exchange({ subjectToken: 'phsvc_abc', requestedSubject: 'person@example.com' }),
        {},
      );
      expect(error).to.equal(outage);
      expect(tokens.generateTokens.called).to.equal(false);
      expect(delegations.recordEvent.called).to.equal(false);
    });

    it('refuses a subject_token_type it does not issue', async () => {
      const { service } = makeService();
      await expectRefusal(
        () =>
          service.exchange({
            subjectToken: 'phsvc_abc',
            subjectTokenType: 'urn:ietf:params:oauth:token-type:saml2',
            requestedSubject: 'person@example.com',
          }),
        { oauthError: 'invalid_request' },
      );
    });

    it('requires a subject to act as', async () => {
      const { service } = makeService();
      await expectRefusal(
        () => service.exchange({ subjectToken: 'phsvc_abc' }),
        { oauthError: 'invalid_request', contains: 'requested_subject' },
      );
    });
  });

  describe('who may be acted as', () => {
    it('refuses someone not on the allow-list', async () => {
      const { service, delegations } = makeService({ allowed: false });

      await expectRefusal(
        () =>
          service.exchange({
            subjectToken: 'phsvc_abc',
            requestedSubject: 'person@example.com',
          }),
        { oauthError: 'invalid_target' },
      );
      expect(delegations.recordEvent.firstCall.args[0].refusedReason).to.equal(
        'not_on_allow_list',
      );
    });

    it('tells every refusal apart in the log but not in the response', async () => {
      // A service token that could distinguish "no such person" from "not on
      // your list" would be a working directory of the organisation.
      const notFound = makeService({
        subjectOk: false,
        refusedReason: 'subject_not_found',
      });
      const refusedForMissing = await expectRefusal(
        () =>
          notFound.service.exchange({
            subjectToken: 'phsvc_abc',
            requestedSubject: 'nobody@example.com',
          }),
        { oauthError: 'invalid_target' },
      );
      sinon.restore();

      const isAdmin = makeService({
        subjectOk: false,
        refusedReason: 'subject_is_admin',
      });
      const refusedForAdmin = await expectRefusal(
        () =>
          isAdmin.service.exchange({
            subjectToken: 'phsvc_abc',
            requestedSubject: 'boss@example.com',
          }),
        { oauthError: 'invalid_target' },
      );

      expect(refusedForMissing.message).to.equal(refusedForAdmin.message);
      expect(isAdmin.delegations.recordEvent.firstCall.args[0].refusedReason).to.equal(
        'subject_is_admin',
      );
    });

    it('writes an audit record for a refusal, not only for a success', async () => {
      const { service, delegations } = makeService({ allowed: false });
      await expectRefusal(
        () =>
          service.exchange({
            subjectToken: 'phsvc_abc',
            requestedSubject: 'person@example.com',
          }),
        {},
      );

      expect(delegations.recordEvent.calledOnce).to.equal(true);
      expect(delegations.recordEvent.firstCall.args[0].outcome).to.equal(
        'refused',
      );
    });

    it('writes an audit record naming the issued token', async () => {
      const { service, delegations } = makeService();
      await service.exchange({
        subjectToken: 'phsvc_abc',
        requestedSubject: 'person@example.com',
      });

      const record = delegations.recordEvent.firstCall.args[0];
      expect(record.outcome).to.equal('issued');
      expect(record.jti).to.equal('issued-jti');
      expect(record.subjectUserId).to.equal(subjectId);
    });
  });

  describe('what the delegated token may do', () => {
    // The person is the token's target, as on the same request's `OAuth tokens generated` line (docs/logging.md).
    it('logs the issued token with the person as target_user_id', async () => {
      const { service, logger } = makeService();
      await service.exchange({
        subjectToken: 'phsvc_abc',
        requestedSubject: 'person@example.com',
      });
      expect(logger.info.args).to.deep.equal([
        [
          'Delegated token issued',
          {
            org_id: orgId,
            service_account_id: serviceAccountId,
            target_user_id: subjectId,
            scopes: ['kb:read', 'semantic:write'],
            expires_in: DELEGATED_TOKEN_LIFETIME_SECONDS,
          },
        ],
      ]);
    });

    it('defaults to the service token’s own scopes', async () => {
      const { service, tokens } = makeService();
      await service.exchange({
        subjectToken: 'phsvc_abc',
        requestedSubject: 'person@example.com',
      });
      expect(tokens.generateTokens.firstCall.args[3]).to.deep.equal([
        'kb:read',
        'semantic:write',
      ]);
    });

    it('honours a narrower request', async () => {
      const { service, tokens } = makeService();
      await service.exchange({
        subjectToken: 'phsvc_abc',
        requestedSubject: 'person@example.com',
        scope: 'kb:read',
      });
      expect(tokens.generateTokens.firstCall.args[3]).to.deep.equal(['kb:read']);
    });

    it('refuses to exceed the service token', async () => {
      const { service } = makeService();
      await expectRefusal(
        () =>
          service.exchange({
            subjectToken: 'phsvc_abc',
            requestedSubject: 'person@example.com',
            scope: 'kb:read agent:execute',
          }),
        { oauthError: 'invalid_scope', contains: 'agent:execute' },
      );
    });

    it('drops agent:execute even if a service token somehow carries it', async () => {
      // Minting refuses it, so this is the backstop for a token issued before
      // that rule existed. The write surface stays shut either way.
      const { service, tokens } = makeService({
        payload: servicePayload({ scope: 'kb:read agent:execute' }),
      });
      await service.exchange({
        subjectToken: 'phsvc_abc',
        requestedSubject: 'person@example.com',
      });
      expect(tokens.generateTokens.firstCall.args[3]).to.deep.equal(['kb:read']);
    });
  });

  /**
   * The Community edition refuses the capability rather than merely lacking a
   * screen to reach it.
   *
   * This is the check that makes the edition boundary hold: the allow-list is
   * an ordinary database collection, so without this a row written straight
   * into Mongo would be enough to turn delegation on in a build that does not
   * offer it.
   */
  describe('an edition that does not offer delegation', () => {
    it('refuses before reading anything', async () => {
      const { service, delegations, tokens } = makeService()
      const community = new TokenExchangeService(
        (service as any).logger,
        (service as any).oauthTokenService,
        (service as any).delegationService,
        false,
      )

      let message = ''
      let code = ''
      try {
        await community.exchange({
          subjectToken: 'svc-token',
          requestedSubject: 'person@example.com',
        } as any)
      } catch (err: any) {
        code = err.code ?? err.error ?? ''
        message = err.message ?? ''
      }

      // The error class prefixes and upper-cases its code.
      expect(code.toLowerCase()).to.contain('unsupported_grant_type')
      expect(message).to.contain('Enterprise')

      // Nothing was looked up, so a hand-written allow-list row changes
      // nothing here.
      expect((delegations.isDelegationAllowed as any).called).to.equal(false)
      expect((delegations.resolveSubject as any).called).to.equal(false)
      void tokens
    })
  })
})
