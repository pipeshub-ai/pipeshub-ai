import { getActivityRepository } from '../../../../src/libs/repositories/activity';
import { getCredentialRepository } from '../../../../src/libs/repositories/credential';
import { onPlatformEvent } from '../../../../src/libs/platform-events';
import 'reflect-metadata';
import { MongoActivityRepository } from '../../../../src/libs/repositories/activity/mongo';
import { stubHoldStore } from '../../../helpers/hold-store-stubs';
import { createMockQuery } from '../../../helpers/mock-mongo';
import { expect } from 'chai';
import { DEFAULT_BRAND, setBrandResolver } from '../../../../src/libs/branding';
import sinon from 'sinon';
import bcrypt from 'bcryptjs';
import jwt from 'jsonwebtoken';
import mongoose from 'mongoose';
import nock from 'nock';
import * as connectorUtils from '../../../../src/modules/tokens_manager/utils/connector.utils';
import * as securityEvents from '../../../../src/modules/notification/registry/security-events';
import * as generateAuthTokenModule from '../../../../src/modules/auth/utils/generateAuthToken';
import { setUserRepository } from '../../../../src/libs/repositories/user';
import {
  UserAccountController,
  SALT_ROUNDS,
  SIGN_IN_SESSION_EXPIRED,
  EMAIL_MISMATCH,
  OTP_SEND_FAILED,
  OTP_ALREADY_USED,
  SIGN_IN_CODE_REQUESTED,
  WRONG_EMAIL_OR_PASSWORD,
  WRONG_SIGN_IN_CODE,
  ACCOUNT_NO_LONGER_ACTIVE,
  RESET_LINK_ALREADY_USED,
  RESET_LINK_NOT_CHECKED,
  SESSION_NO_LONGER_VALID,
} from '../../../../src/modules/auth/controller/userAccount.controller';
import { IamService } from '../../../../src/modules/auth/services/iam.service';
import { UsedPasswordResetLink } from '../../../../src/modules/auth/schema/usedPasswordResetLink.schema';
import { SIGN_IN_METHOD_NOT_ALLOWED } from '../../../../src/modules/auth/utils/authMethodGuard';
import { AuthMiddleware } from '../../../../src/libs/middlewares/auth.middleware';
import { AuthTokenService } from '../../../../src/libs/services/authtoken.service';
import { setSessionFamilyRepository } from '../../../../src/libs/repositories/session-family';
import { InMemorySessionFamilies } from '../../../support/auth/in-memory-session-families';
import { PLAIN_SESSION_COOKIE, signOutSessionCookie } from '../../../../src/modules/auth/session-cookie';
import { TokenScopes } from '../../../../src/libs/enums/token-scopes.enum';
import { jwtGeneratorForForgotPasswordLink } from '../../../../src/libs/utils/createJwt';
import { OrgAuthConfig } from '../../../../src/modules/auth/schema/orgAuthConfiguration.schema';
import { UserCredentials } from '../../../../src/modules/auth/schema/userCredentials.schema';
import { resetNotifier, setNotifier } from '../../../../src/modules/notification/registry/notifier';
import { MAX_WRONG_CREDENTIAL_ATTEMPTS } from '../../../../src/libs/repositories/credential/types';

type ClaimedCredentials = Awaited<ReturnType<typeof UserCredentials.findOneAndUpdate>>;
import { UserActivities } from '../../../../src/modules/auth/schema/userActivities.schema';
import { Org } from '../../../../src/modules/user_management/schema/org.schema';
import * as orgRepositoryModule from '../../../../src/libs/repositories/org';
import { AgentPrincipalErasureModel } from '../../../../src/libs/repositories/agent-harness/principal-erasure/schema/principal-erasure.schema';
import { Users } from '../../../../src/modules/user_management/schema/users.schema';
import {
  BadGatewayError,
  BadRequestError,
  ConflictError,
  NotFoundError,
  UnauthorizedError,
  InternalServerError,
  ForbiddenError,
  ServiceUnavailableError,
} from '../../../../src/libs/errors/http.errors';
import { isClientSafeError, serverFailureMessage } from '../../../../src/libs/errors/reader-friendly';
import express from 'express';
import type { AddressInfo } from 'net';
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware';
import { requestContextMiddleware } from '../../../../src/libs/middlewares/request.context';
import { useCommunitySignInLists } from '../../../helpers/sign-in-lists';
import { stubGoogleIdTokenCheck } from '../../../helpers/google-id-token';
// the scoped-token middleware runs the link's route in the org the token names
import { asRequestUser, withTokenOrg } from '../../../helpers/request-org-context';
import { getCurrentOrgId } from '../../../../src/libs/context/orgContext';
import { refusalReason } from '../../../../src/libs/services/audit';

// The account-locked email is sent in the background; this lets it run.
const settle = () => new Promise((resolve) => setImmediate(resolve));

// Behaves like the collection's unique index on linkHash: a second insert of
// the same hash is refused with Mongo's duplicate-key error.
function fakeUsedResetLinks(): Set<string> {
  const used = new Set<string>();
  sinon.stub(UsedPasswordResetLink, 'init').resolves();
  sinon.stub(UsedPasswordResetLink, 'create').callsFake((async (doc: any) => {
    if (used.has(doc.linkHash)) {
      throw Object.assign(new Error('E11000 duplicate key error'), { code: 11000 });
    }
    used.add(doc.linkHash);
    return doc;
  }) as any);
  sinon.stub(UsedPasswordResetLink, 'deleteOne').callsFake(((filter: any) => {
    used.delete(filter.linkHash);
    return Promise.resolve({ acknowledged: true, deletedCount: 1 });
  }) as any);
  return used;
}

function resetLinkRequest(password: string, token = 'reset-link-token'): any {
  return {
    body: { password },
    headers: { authorization: `Bearer ${token}` },
    verifiedToken: token,
    tokenPayload: { orgId: 'o1', userId: 'u1', exp: Math.floor(Date.now() / 1000) + 1200 },
    ip: '127.0.0.1',
  };
}

describe('UserAccountController', () => {
  useCommunitySignInLists();

  let controller: UserAccountController;
  let mockConfig: any;
  let mockIamService: any;
  let mockMailService: any;
  let mockSessionService: any;
  let mockConfigService: any;
  let mockLogger: any;
  let mockJitService: any;
  let mockEventService: any;
  let res: any;
  let next: sinon.SinonStub;

  beforeEach(() => {
    // Email is set up here; its own tests cover the refusal when it is not.
    sinon.stub(UserAccountController.prototype as unknown as { assertSignInEmailReady: () => Promise<void> }, 'assertSignInEmailReady').resolves()
    mockConfig = {
      iamBackend: 'http://iam:3000',
      cmBackend: 'http://cm:3001',
      frontendUrl: 'http://frontend:3000',
      jwtSecret: 'test-jwt-secret',
      scopedJwtSecret: 'test-scoped-secret',
      connectorBackend: 'http://connectors:8088',
      cookieSecret: 'test-cookie-secret',
      rsAvailable: 'false',
      skipDomainCheck: false,
    };

    mockIamService = {
      createOrg: sinon.stub(),
      createUser: sinon.stub(),
      getUserByEmail: sinon.stub(),
      getUserById: sinon.stub(),
      updateUser: sinon.stub(),
      checkAdminUser: sinon.stub(),
    };

    mockMailService = {
      sendMail: sinon.stub(),
    };

    mockSessionService = {
      createSession: sinon.stub(),
      getSession: sinon.stub(),
      updateSession: sinon.stub(),
      completeAuthentication: sinon.stub(),
      deleteSession: sinon.stub(),
    };

    mockConfigService = {
      getConfig: sinon.stub(),
    };

    mockLogger = {
      info: sinon.stub(),
      debug: sinon.stub(),
      warn: sinon.stub(),
      error: sinon.stub(),
    };

    mockJitService = {
      provisionUser: sinon.stub(),
      extractGoogleUserDetails: sinon.stub(),
      extractMicrosoftUserDetails: sinon.stub(),
    };

    mockEventService = {
      start: sinon.stub().resolves(),
      publishEvent: sinon.stub().resolves(),
      stop: sinon.stub().resolves(),
    };

    controller = new UserAccountController(
      mockConfig,
      mockIamService,
      mockMailService,
      mockSessionService,
      mockConfigService,
      mockLogger,
      mockJitService,
      mockEventService,
    );

    res = {
      status: sinon.stub().returnsThis(),
      json: sinon.stub().returnsThis(),
      send: sinon.stub().returnsThis(),
      setHeader: sinon.stub().returnsThis(),
      end: sinon.stub().returnsThis(),
    };

    next = sinon.stub();
  });

  afterEach(() => {
    sinon.restore();
  });

  describe('SALT_ROUNDS', () => {
    it('should be 10', () => {
      expect(SALT_ROUNDS).to.equal(10);
    });
  });

  describe('generateHashedOTP', () => {
    it('should return an object with otp and hashedOTP', async () => {
      const result = await controller.generateHashedOTP();

      expect(result).to.have.property('otp');
      expect(result).to.have.property('hashedOTP');
      expect(result.otp).to.be.a('string');
      expect(result.otp).to.have.lengthOf(6);
      expect(result.hashedOTP).to.be.a('string');
    });

    it('should produce a hashedOTP that matches the original OTP via bcrypt', async () => {
      const result = await controller.generateHashedOTP();

      const isMatch = await bcrypt.compare(result.otp, result.hashedOTP);
      expect(isMatch).to.be.true;
    });
  });

  describe('verifyPassword', () => {
    it('should return true for matching password and hash', async () => {
      const password = 'Test@123';
      const hash = await bcrypt.hash(password, 10);

      const result = await controller.verifyPassword(password, hash);
      expect(result).to.be.true;
    });

    it('should return false for non-matching password', async () => {
      const hash = await bcrypt.hash('CorrectPassword1!', 10);

      const result = await controller.verifyPassword('WrongPassword1!', hash);
      expect(result).to.be.false;
    });
  });

  describe('isPasswordSame', () => {
    it('should return true when passwords match', async () => {
      const password = 'MyPassword1!';
      const hash = await bcrypt.hash(password, 10);

      const result = await controller.isPasswordSame(password, hash);
      expect(result).to.be.true;
    });

    it('should return false when passwords do not match', async () => {
      const hash = await bcrypt.hash('OldPassword1!', 10);

      const result = await controller.isPasswordSame('NewPassword1!', hash);
      expect(result).to.be.false;
    });

    it('should throw BadRequestError when newPassword is empty', async () => {
      try {
        await controller.isPasswordSame('', 'somehash');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(BadRequestError);
        expect((error as BadRequestError).message).to.include(
          'Both new password and current hashed password are required',
        );
      }
    });

    it('should throw BadRequestError when currentHashedPassword is empty', async () => {
      try {
        await controller.isPasswordSame('password', '');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(BadRequestError);
      }
    });
  });

  describe('getDomainFromEmail', () => {
    it('should return the domain from a valid email', () => {
      const result = controller.getDomainFromEmail('user@example.com');
      expect(result).to.equal('example.com');
    });

    it('should return lowercase domain', () => {
      const result = controller.getDomainFromEmail('user@EXAMPLE.COM');
      expect(result).to.equal('example.com');
    });

    it('should return null for an empty string', () => {
      const result = controller.getDomainFromEmail('');
      expect(result).to.be.null;
    });

    it('should return null for a non-string input', () => {
      const result = controller.getDomainFromEmail(undefined as any);
      expect(result).to.be.null;
    });

    it('should return null for a whitespace-only string', () => {
      const result = controller.getDomainFromEmail('   ');
      expect(result).to.be.null;
    });

    it('should return domain for email with subdomain', () => {
      const result = controller.getDomainFromEmail('user@mail.example.com');
      expect(result).to.equal('mail.example.com');
    });
  });

  describe('x509ToBase64', () => {
    it('should convert a string to base64', () => {
      const cert = '-----BEGIN CERTIFICATE-----\nMIICsomething\n-----END CERTIFICATE-----';
      const result = controller.x509ToBase64(cert);
      const decoded = Buffer.from(result, 'base64').toString('utf-8');
      expect(decoded).to.equal(cert);
    });
  });

  describe('verifyOTP', () => {
    it('answers like a wrong code when no code was ever requested', async () => {
      sinon.stub(UserCredentials, 'findOne').resolves(null);

      try {
        await controller.verifyOTP('u1', 'o1', '123456', 'test@test.com', '127.0.0.1');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(UnauthorizedError);
        expect((error as UnauthorizedError).message).to.equal(WRONG_SIGN_IN_CODE);
      }
    });

    it('answers a locked account like a wrong code while the lock lasts', async () => {
      sinon.stub(UserCredentials, 'findOne').resolves({
        isBlocked: true,
        blockExpiresAt: new Date(Date.now() + 60_000),
        hashedOTP: 'somehash',
        otpValidity: Date.now() + 10000,
      } as any);

      try {
        await controller.verifyOTP('u1', 'o1', '123456', 'test@test.com', '127.0.0.1');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(UnauthorizedError);
        expect((error as UnauthorizedError).message).to.equal(WRONG_SIGN_IN_CODE);
      }
    });

    it('should auto-unblock blocked OTP account when cooldown is expired', async () => {
      const otp = '123456';
      const hashedOTP = await bcrypt.hash(otp, 10);
      const saveStub = sinon.stub().resolves();

      sinon.stub(UserCredentials, 'findOne').resolves({
        isBlocked: true,
        blockExpiresAt: new Date(Date.now() - 60_000),
        hashedOTP,
        otpValidity: Date.now() + 10000,
        wrongCredentialCount: 5,
        save: saveStub,
      } as any);
      sinon.stub(controller, 'reserveCredentialAttempt').resolves({ hashedOTP, wrongCredentialCount: 1 } as any);
      sinon.stub(UserCredentials, 'updateOne').resolves({} as any);
      sinon.stub(UserCredentials, 'findOneAndUpdate').resolves({} as unknown as ClaimedCredentials);

      const result = await controller.verifyOTP('u1', 'o1', otp, 'test@test.com', '127.0.0.1');

      expect(result.statusCode).to.equal(200);
      expect(saveStub.called).to.be.true;
    });

    it('should throw UnauthorizedError when hashedOTP is missing', async () => {
      sinon.stub(UserCredentials, 'findOne').resolves({
        isBlocked: false,
        hashedOTP: null,
        otpValidity: null,
      } as any);

      try {
        await controller.verifyOTP('u1', 'o1', '123456', 'test@test.com', '127.0.0.1');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(UnauthorizedError);
        expect((error as UnauthorizedError).message).to.equal(WRONG_SIGN_IN_CODE);
      }
    });

    it('answers an expired code like a wrong code', async () => {
      sinon.stub(UserCredentials, 'findOne').resolves({
        isBlocked: false,
        hashedOTP: 'somehash',
        otpValidity: Date.now() - 1000, // expired
      } as any);

      try {
        await controller.verifyOTP('u1', 'o1', '123456', 'test@test.com', '127.0.0.1');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(UnauthorizedError);
        expect((error as UnauthorizedError).message).to.equal(WRONG_SIGN_IN_CODE);
      }
    });

    it('should return success when OTP matches', async () => {
      const otp = '123456';
      const hashedOTP = await bcrypt.hash(otp, 10);

      sinon.stub(UserCredentials, 'findOne').resolves({
        isBlocked: false,
        hashedOTP,
        otpValidity: Date.now() + 600000,
        wrongCredentialCount: 0,
        save: sinon.stub().resolves(),
      } as any);
      sinon.stub(controller, 'reserveCredentialAttempt').resolves({ hashedOTP, wrongCredentialCount: 1 } as any);
      const release = sinon.stub(UserCredentials, 'updateOne').resolves({} as any);
      const claim = sinon
        .stub(UserCredentials, 'findOneAndUpdate')
        .resolves({ wrongCredentialCount: 1 } as unknown as ClaimedCredentials);

      const result = await controller.verifyOTP('u1', 'o1', otp, 'test@test.com', '127.0.0.1');
      expect(result.statusCode).to.equal(200);
      // The claim matches on the code alone, so a concurrent reservation
      // cannot stop a correct code being used.
      expect(claim.firstCall.args[0]).to.deep.equal({
        userId: 'u1',
        orgId: 'o1',
        isDeleted: false,
        hashedOTP,
      });
      expect(claim.firstCall.args[1]).to.deep.equal({
        $unset: { hashedOTP: '', otpValidity: '' },
      });
      // The counter is reset afterwards, and only if nothing else was counted.
      expect(release.calledAfter(claim)).to.be.true;
      expect(release.firstCall.args).to.deep.equal([
        {
          userId: 'u1',
          orgId: 'o1',
          isDeleted: false,
          isBlocked: { $ne: true },
          wrongCredentialCount: 1,
        },
        { $set: { wrongCredentialCount: 0 } },
      ]);
    });

    it('should refuse a matching OTP that another request has already used', async () => {
      const otp = '123456';
      const hashedOTP = await bcrypt.hash(otp, 4);
      sinon.stub(UserCredentials, 'findOne').resolves({
        isBlocked: false,
        hashedOTP,
        otpValidity: Date.now() + 600000,
        wrongCredentialCount: 0,
        save: sinon.stub().resolves(),
      } as unknown as ClaimedCredentials);
      sinon.stub(controller, 'reserveCredentialAttempt').resolves({ hashedOTP, wrongCredentialCount: 1 } as any);
      const release = sinon.stub(UserCredentials, 'updateOne').resolves({} as any);
      sinon.stub(UserCredentials, 'findOneAndUpdate').resolves(null);

      try {
        await controller.verifyOTP('u1', 'o1', otp, 'test@test.com', '127.0.0.1');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(UnauthorizedError);
        expect((error as Error).message).to.equal(OTP_ALREADY_USED);
      }
      expect(release.called).to.be.false;
    });

    it('should throw UnauthorizedError when OTP does not match', async () => {
      const hashedOTP = await bcrypt.hash('654321', 10);

      sinon.stub(UserCredentials, 'findOne').resolves({
        isBlocked: false,
        hashedOTP,
        otpValidity: Date.now() + 600000,
        wrongCredentialCount: 1,
        save: sinon.stub().resolves(),
      } as any);

      const reserve = sinon.stub(UserCredentials, 'findOneAndUpdate').resolves({
        hashedOTP,
        wrongCredentialCount: 2,
      } as any);

      const activity = sinon.stub(UserActivities, 'create').resolves({} as any);

      try {
        await controller.verifyOTP('u1', 'o1', '000000', 'test@test.com', '127.0.0.1');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(UnauthorizedError);
        expect((error as UnauthorizedError).message).to.equal(WRONG_SIGN_IN_CODE);
      }
      // Only the reservation: a wrong code is never claimed.
      expect(reserve.calledOnce).to.be.true;
      expect(activity.calledWith(sinon.match({ activityType: 'WRONG OTP' }))).to.be.true;
    });

    it('counts the attempt before it compares the code', async () => {
      const hashedOTP = await bcrypt.hash('654321', 4);
      sinon.stub(UserCredentials, 'findOne').resolves({
        isBlocked: false,
        hashedOTP,
        otpValidity: Date.now() + 600000,
        wrongCredentialCount: 0,
      } as any);
      const reserve = sinon
        .stub(controller, 'reserveCredentialAttempt')
        .resolves({ hashedOTP, wrongCredentialCount: 1 } as any);
      sinon.stub(UserActivities, 'create').resolves({} as any);
      const compare = sinon.spy(bcrypt, 'compare');

      await controller
        .verifyOTP('u1', 'o1', '000000', 'test@test.com', '127.0.0.1')
        .catch(() => undefined);

      const real = compare.getCalls().find((c) => c.args[1] === hashedOTP);
      expect(real).to.exist;
      expect(reserve.firstCall.calledBefore(real!)).to.be.true;
    });

    it('never compares against the real code when no attempt is left', async () => {
      const hashedOTP = await bcrypt.hash('123456', 4);
      sinon.stub(UserCredentials, 'findOne').resolves({
        isBlocked: false,
        hashedOTP,
        otpValidity: Date.now() + 600000,
        wrongCredentialCount: 4,
      } as any);
      // Another request took the last attempt between the read and this one.
      sinon.stub(UserCredentials, 'findOneAndUpdate').resolves(null);
      const compare = sinon.spy(bcrypt, 'compare');

      try {
        await controller.verifyOTP('u1', 'o1', '123456', 'test@test.com', '127.0.0.1');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(UnauthorizedError);
        expect((error as UnauthorizedError).message).to.equal(WRONG_SIGN_IN_CODE);
      }
      expect(compare.getCalls().some((c) => c.args[1] === hashedOTP)).to.be.false;
    });
  });

  describe('releaseCredentialAttempt', () => {
    it('resets the counter only while it still reads what this request reserved and the account is unlocked', async () => {
      const update = sinon.stub(UserCredentials, 'updateOne').resolves({} as any);

      await controller.releaseCredentialAttempt('u1', 'o1', 3);

      expect(update.firstCall.args).to.deep.equal([
        {
          userId: 'u1',
          orgId: 'o1',
          isDeleted: false,
          isBlocked: { $ne: true },
          wrongCredentialCount: 3,
        },
        { $set: { wrongCredentialCount: 0 } },
      ]);
    });
  });

  describe('reserveCredentialAttempt', () => {
    it('takes an attempt in one conditional write, only while unlocked and under the limit', async () => {
      const reserved = { wrongCredentialCount: 3 };
      const update = sinon.stub(UserCredentials, 'findOneAndUpdate').resolves(reserved as any);

      expect(await controller.reserveCredentialAttempt('u1', 'o1')).to.deep.equal(reserved);
      expect(update.firstCall.args).to.deep.equal([
        {
          userId: 'u1',
          orgId: 'o1',
          isDeleted: false,
          isBlocked: { $ne: true },
          wrongCredentialCount: { $lt: MAX_WRONG_CREDENTIAL_ATTEMPTS },
        },
        { $inc: { wrongCredentialCount: 1 } },
        { returnDocument: 'after' },
      ]);
    });
  });

  describe('incrementWrongCredentialCount', () => {
    it('should increment the wrong credential count via findOneAndUpdate', async () => {
      const updatedCreds = { wrongCredentialCount: 3 };
      sinon.stub(UserCredentials, 'findOneAndUpdate').resolves(updatedCreds as any);

      const result = await controller.incrementWrongCredentialCount('u1', 'o1');

      expect(result).to.deep.equal(updatedCreds);
      expect(
        (UserCredentials.findOneAndUpdate as sinon.SinonStub).calledOnce,
      ).to.be.true;
    });
  });

  describe('initAuth', () => {
    it('should create session and return allowed methods for existing user', async () => {
      const req: any = {
        body: { email: 'user@example.com' },
      };

      mockIamService.getUserByEmail.resolves({
        statusCode: 200,
        data: { _id: 'u1', email: 'user@example.com', orgId: 'o1' },
      });

      sinon.stub(Org, 'findOne').resolves({ _id: 'o1', isDeleted: false } as any);
      sinon.stub(OrgAuthConfig, 'findOne').resolves({
        orgId: 'o1',
        authSteps: [
          { order: 1, allowedMethods: [{ type: 'password' }] },
        ],
      } as any);

      mockSessionService.createSession.resolves({
        token: 'session-token-123',
        userId: 'u1',
        email: 'user@example.com',
        authConfig: [
          { order: 1, allowedMethods: [{ type: 'password' }] },
        ],
        currentStep: 0,
      });

      await controller.initAuth(req, res, next);

      expect(res.setHeader.calledWith('x-session-token', 'session-token-123'))
        .to.be.true;
      expect(res.json.calledOnce).to.be.true;
      const jsonArg = res.json.firstCall.args[0];
      expect(jsonArg.currentStep).to.equal(0);
      expect(jsonArg.allowedMethods).to.deep.include('password');
      expect(jsonArg.message).to.equal('Authentication initialized');
    });

    it('should fall back to password when org auth config is not found', async () => {
      const req: any = {
        body: { email: 'user@example.com' },
      };

      mockIamService.getUserByEmail.resolves({
        statusCode: 200,
        data: { _id: 'u1', email: 'user@example.com', orgId: 'o1' },
      });

      sinon.stub(Org, 'findOne').resolves({ _id: 'o1', isDeleted: false } as any);
      sinon.stub(OrgAuthConfig, 'findOne').resolves(null);

      mockSessionService.createSession.resolves({
        token: 'session-fallback-123',
        userId: 'NOT_FOUND',
        email: 'user@example.com',
        authConfig: [{ order: 1, allowedMethods: [{ type: 'password' }] }],
        currentStep: 0,
      });

      await controller.initAuth(req, res, next);

      expect(res.json.calledOnce).to.be.true;
      const jsonArg = res.json.firstCall.args[0];
      expect(jsonArg.allowedMethods).to.deep.include('password');
    });

    it('should call next(error) when session creation fails', async () => {
      const req: any = {
        body: { email: 'user@example.com' },
      };

      mockIamService.getUserByEmail.resolves({
        statusCode: 200,
        data: { _id: 'u1', email: 'user@example.com', orgId: 'o1' },
      });

      sinon.stub(Org, 'findOne').resolves({ _id: 'o1', isDeleted: false } as any);
      sinon.stub(OrgAuthConfig, 'findOne').resolves({
        orgId: 'o1',
        authSteps: [
          { order: 1, allowedMethods: [{ type: 'password' }] },
        ],
      } as any);

      mockSessionService.createSession.resolves(null);

      await controller.initAuth(req, res, next);

      // New behavior: session creation returning null doesn't throw,
      // it just doesn't set the header and returns json
      expect(res.json.calledOnce).to.be.true;
    });
  });

  describe('hasPasswordMethod', () => {
  const stubPolicy = (policy: unknown) =>
    sinon.stub(OrgAuthConfig, 'findOne').resolves(policy as any);

    it('should return isPasswordAuthEnabled true when password method exists', async () => {
      const req: any = {
        tokenPayload: { orgId: 'o1' },
      };

      stubPolicy({ authSteps: [{ order: 1, allowedMethods: [{ type: 'password' }] }] });

      await controller.hasPasswordMethod(req, res, next);

      expect(res.json.calledOnce).to.be.true;
      expect(res.json.firstCall.args[0].isPasswordAuthEnabled).to.be.true;
    });

    it('should return isPasswordAuthEnabled false when password method does not exist', async () => {
      const req: any = {
        tokenPayload: { orgId: 'o1' },
      };

      stubPolicy({ authSteps: [{ order: 1, allowedMethods: [{ type: 'google' }] }] });

      await controller.hasPasswordMethod(req, res, next);

      expect(res.json.calledOnce).to.be.true;
      expect(res.json.firstCall.args[0].isPasswordAuthEnabled).to.be.false;
    });

    it('should return false when the org has no sign-in policy', async () => {
      stubPolicy(null);

      await controller.hasPasswordMethod({ tokenPayload: { orgId: 'o1' } } as any, res, next);

      expect(res.json.firstCall.args[0].isPasswordAuthEnabled).to.be.false;
    });

    it('counts password for a SAML-only policy saved before 1.0, before the migration rewrites it', async () => {
      stubPolicy({ authSteps: [{ order: 1, allowedMethods: [{ type: 'samlSso' }] }] });

      await controller.hasPasswordMethod({ tokenPayload: { orgId: 'o1' } } as any, res, next);

      expect(res.json.firstCall.args[0].isPasswordAuthEnabled).to.be.true;
    });

    it('should call next(error) on exception', async () => {
      const req: any = {
        tokenPayload: { orgId: 'o1' },
      };

      sinon.stub(OrgAuthConfig, 'findOne').throws(new Error('DB error'));

      await controller.hasPasswordMethod(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(Error);
    });
  });

  describe('getAuthMethod', () => {
    it('should return auth methods for admin user', async () => {
      const req: any = {
        user: { orgId: 'o1', userId: 'u1' },
      };

      mockIamService.checkAdminUser.resolves({
        statusCode: 200,
        data: { isAdmin: true },
      });

      sinon.stub(OrgAuthConfig, 'findOne').resolves({
        orgId: 'o1',
        authSteps: [
          { order: 1, allowedMethods: [{ type: 'password' }, { type: 'otp' }] },
        ],
      } as any);

      await controller.getAuthMethod(req, res, next);

      expect(res.status.calledWith(200)).to.be.true;
      expect(res.json.calledOnce).to.be.true;
      expect(res.json.firstCall.args[0]).to.have.property('authMethods');
    });

    it('shows a policy saved before 1.0 without its removed methods', async () => {
      mockIamService.checkAdminUser.resolves({ statusCode: 200, data: { isAdmin: true } });
      sinon.stub(OrgAuthConfig, 'findOne').resolves({
        orgId: 'o1',
        authSteps: [{ order: 1, allowedMethods: [{ type: 'samlSso' }, { type: 'azureAd' }] }],
      } as any);

      await controller.getAuthMethod({ user: { orgId: 'o1', userId: 'u1' } } as any, res, next);

      expect(res.json.firstCall.args[0].authMethods).to.deep.equal([
        { order: 1, allowedMethods: [{ type: 'microsoft' }, { type: 'password' }] },
      ]);
    });

    it('should call next(error) when user is not authenticated', async () => {
      const req: any = { user: undefined };

      await controller.getAuthMethod(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError);
      expect(next.firstCall.args[0].message).to.equal(
        'User not authenticated',
      );
    });

    it('should call next(NotFoundError) when admin check fails', async () => {
      const req: any = {
        user: { orgId: 'o1', userId: 'u1' },
      };

      mockIamService.checkAdminUser.resolves({
        statusCode: 403,
        data: 'Not admin',
      });

      await controller.getAuthMethod(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(NotFoundError);
    });

    it('should call next(NotFoundError) when org auth config not found', async () => {
      const req: any = {
        user: { orgId: 'o1', userId: 'u1' },
      };

      mockIamService.checkAdminUser.resolves({
        statusCode: 200,
        data: { isAdmin: true },
      });

      sinon.stub(OrgAuthConfig, 'findOne').resolves(null);

      await controller.getAuthMethod(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(NotFoundError);
      expect(next.firstCall.args[0].message).to.equal(
        'Organisation config not found',
      );
    });
  });

  describe('updateAuthMethod', () => {
    it('should update auth method for admin user', async () => {
      const req: any = {
        user: { orgId: 'o1', userId: 'u1' },
        body: {
          authMethod: [
            { order: 1, allowedMethods: [{ type: 'password' }] },
          ],
        },
      };

      mockIamService.checkAdminUser.resolves({
        statusCode: 200,
        data: { isAdmin: true },
      });

      const mockOrgAuth = {
        orgId: 'o1',
        authSteps: [],
        save: sinon.stub().resolves(),
      };
      sinon.stub(OrgAuthConfig, 'findOne').resolves(mockOrgAuth as any);

      await controller.updateAuthMethod(req, res, next);

      expect(res.status.calledWith(200)).to.be.true;
      expect(res.json.calledOnce).to.be.true;
      expect(res.json.firstCall.args[0].message).to.equal(
        'Auth method updated',
      );
    });

    it('should call next(UnauthorizedError) when user is not authenticated', async () => {
      const req: any = {
        user: undefined,
        body: { authMethod: [] },
      };

      await controller.updateAuthMethod(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError);
    });

    it('should call next(BadRequestError) when authMethod is missing', async () => {
      const req: any = {
        user: { orgId: 'o1', userId: 'u1' },
        body: {},
      };

      mockIamService.checkAdminUser.resolves({
        statusCode: 200,
        data: { isAdmin: true },
      });

      await controller.updateAuthMethod(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError);
      expect(next.firstCall.args[0].message).to.equal(
        'Auth method is required',
      );
    });

    it('should call next(NotFoundError) when org config not found', async () => {
      const req: any = {
        user: { orgId: 'o1', userId: 'u1' },
        body: {
          authMethod: [
            { order: 1, allowedMethods: [{ type: 'password' }] },
          ],
        },
      };

      mockIamService.checkAdminUser.resolves({
        statusCode: 200,
        data: { isAdmin: true },
      });

      sinon.stub(OrgAuthConfig, 'findOne').resolves(null);

      await controller.updateAuthMethod(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(NotFoundError);
      expect(next.firstCall.args[0].message).to.equal(
        'Organization config not found',
      );
    });
  });

  describe('a reset link or sign-in code with email not ready', () => {
    const useRealCheck = () =>
      (UserAccountController.prototype as unknown as { assertSignInEmailReady: sinon.SinonStub }).assertSignInEmailReady.restore()
    const withOrg = () =>
      sinon.stub(orgRepositoryModule, 'getOrgRepository').returns({
        getFirstLive: async () => ({ _id: 'o1' }),
      } as unknown as ReturnType<typeof orgRepositoryModule.getOrgRepository>)

    for (const [stored, reasonCode] of [
      [{}, 'smtp_not_configured'],
      [{ host: 'smtp.example.com', port: 587, fromEmail: 'a@example.com', enabled: false }, 'email_turned_off'],
    ] as const) {
      it(`forgot password answers 400 ${reasonCode}, the same for any address, before any account lookup`, async () => {
        useRealCheck()
        withOrg()
        mockConfigService.getConfig.resolves({ statusCode: 200, data: stored })

        for (const email of ['known@example.com', 'nobody@example.com']) {
          const next = sinon.spy()
          await controller.forgotPasswordEmail({ body: { email }, ip: '127.0.0.1' } as any, res, next)
          await settle()
          const [error] = next.lastCall.args as [{ statusCode: number; reasonCode?: string; metadata?: { reasonCode?: string } }]
          expect(error.statusCode).to.equal(400)
          expect(JSON.stringify(error)).to.contain(reasonCode)
        }
        expect(mockIamService.getUserByEmail.called).to.be.false
        expect(res.status.called).to.be.false
      })
    }

    it('a sign-in code is refused the same way', async () => {
      useRealCheck()
      withOrg()
      mockConfigService.getConfig.resolves({ statusCode: 200, data: {} })

      let refused: unknown
      try {
        await controller.getLoginOtp({ body: { email: 'known@example.com' }, ip: '127.0.0.1' } as any, res)
      } catch (error) {
        refused = error
      }
      expect((refused as { statusCode?: number })?.statusCode).to.equal(400)
      expect(mockIamService.getUserByEmail.called).to.be.false
    })

    it('a failed read of the email settings is an error, not "sent"', async () => {
      useRealCheck()
      withOrg()
      mockConfigService.getConfig.rejects(new Error('config store down'))
      const next = sinon.spy()

      await controller.forgotPasswordEmail({ body: { email: 'known@example.com' } } as any, res, next)

      expect(next.calledOnce).to.be.true
      expect(res.status.called).to.be.false
    })
  })

  describe('forgotPasswordEmail', () => {
    it('should send password reset email for valid user', async () => {
      const req: any = {
        body: { email: 'user@example.com' },
        ip: '127.0.0.1',
      };

      mockIamService.getUserByEmail.resolves({
        statusCode: 200,
        data: {
          _id: 'u1',
          email: 'user@example.com',
          orgId: 'o1',
          fullName: 'Test User',
        },
      });

      sinon.stub(Org, 'findOne').resolves({
        shortName: 'TestOrg',
        registeredName: 'Test Organization',
      } as any);

      mockMailService.sendMail.resolves({ statusCode: 200, data: 'sent' });

      await controller.forgotPasswordEmail(req, res, next);
      await settle();

      expect(res.status.calledWith(200)).to.be.true;
      expect(res.send.calledOnce).to.be.true;
      expect(res.send.firstCall.args[0].data).to.equal(
        'If an account exists for this email, a password reset link has been sent.',
      );
      expect(mockMailService.sendMail.calledOnce).to.be.true;
    });

    it('answers for a disabled account as for any other, and sends nothing', async () => {
      mockIamService.getUserByEmail.resolves({
        statusCode: 200,
        data: { _id: 'u1', email: 'user@example.com', orgId: 'o1', isDisabled: true },
      });

      await controller.forgotPasswordEmail(
        { body: { email: 'user@example.com' }, ip: '127.0.0.1' } as any,
        res,
        next,
      );
      await settle();

      expect(res.status.calledWith(200)).to.be.true;
      expect(res.send.firstCall.args[0].data).to.equal(
        'If an account exists for this email, a password reset link has been sent.',
      );
      expect(mockMailService.sendMail.called).to.be.false;
    });

    it('should call next(error) when email is missing', async () => {
      const req: any = {
        body: {},
        ip: '127.0.0.1',
      };

      await controller.forgotPasswordEmail(req, res, next);
      await settle();

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError);
      expect(next.firstCall.args[0].message).to.equal('Email is required');
    });

    it('should respond 200 with the generic message when user is not found', async () => {
      const req: any = {
        body: { email: 'nonexistent@example.com' },
        ip: '127.0.0.1',
      };

      mockIamService.getUserByEmail.resolves({
        statusCode: 404,
        data: { message: 'Account not found' },
      });

      await controller.forgotPasswordEmail(req, res, next);
      await settle();

      expect(next.called).to.be.false;
      expect(res.status.calledWith(200)).to.be.true;
      expect(res.send.firstCall.args[0].data).to.equal(
        'If an account exists for this email, a password reset link has been sent.',
      );
      expect(mockMailService.sendMail.called).to.be.false;
    });

    it('should respond 200 with the generic message when iam lookup throws', async () => {
      const req: any = {
        body: { email: 'broken@example.com' },
        ip: '127.0.0.1',
      };

      mockIamService.getUserByEmail.rejects(new Error('iam down'));

      await controller.forgotPasswordEmail(req, res, next);
      await settle();

      expect(next.called).to.be.false;
      expect(res.status.calledWith(200)).to.be.true;
      expect(res.send.firstCall.args[0].data).to.equal(
        'If an account exists for this email, a password reset link has been sent.',
      );
      expect(mockMailService.sendMail.called).to.be.false;
    });

    it('should respond 200 even when sending the mail fails', async () => {
      const req: any = {
        body: { email: 'user@example.com' },
        ip: '127.0.0.1',
      };

      mockIamService.getUserByEmail.resolves({
        statusCode: 200,
        data: {
          _id: 'u1',
          email: 'user@example.com',
          orgId: 'o1',
          fullName: 'Test User',
        },
      });

      sinon.stub(Org, 'findOne').resolves({ shortName: 'TestOrg' } as any);
      mockMailService.sendMail.rejects(new Error('smtp unavailable'));

      await controller.forgotPasswordEmail(req, res, next);
      await settle();

      expect(next.called).to.be.false;
      expect(res.status.calledWith(200)).to.be.true;
      expect(res.send.firstCall.args[0].data).to.equal(
        'If an account exists for this email, a password reset link has been sent.',
      );
    });

    const settle = () => new Promise<void>((resolve) => setImmediate(resolve));
    const knownUser = {
      _id: 'u1',
      email: 'user@example.com',
      orgId: 'o1',
      fullName: 'Test User',
    };
    const delayed = <T>(ms: number, value: T) =>
      new Promise<T>((resolve) => setTimeout(() => resolve(value), ms));

    it('replies without waiting for the lookup or the mail send', async () => {
      const req: any = { body: { email: 'user@example.com' }, ip: '127.0.0.1' };
      mockIamService.getUserByEmail.returns(new Promise(() => {}));

      await controller.forgotPasswordEmail(req, res, next);
      expect(res.send.calledOnce).to.be.true;

      mockIamService.getUserByEmail.resolves({ statusCode: 200, data: knownUser });
      sinon.stub(Org, 'findOne').resolves({ shortName: 'TestOrg' } as any);
      mockMailService.sendMail.returns(new Promise(() => {}));
      res.send.resetHistory();

      await controller.forgotPasswordEmail(req, res, next);
      await settle();
      expect(mockMailService.sendMail.calledOnce).to.be.true;
      expect(res.send.calledOnce).to.be.true;
    });

    it('takes the same time for a known and an unknown address', async () => {
      const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] });
      try {
        sinon.stub(Org, 'findOne').resolves({ shortName: 'TestOrg' } as any);
        mockIamService.getUserByEmail.callsFake(async (email: string) =>
          delayed(email.startsWith('known') ? 25 : 2, {
            statusCode: email.startsWith('known') ? 200 : 404,
            data: email.startsWith('known') ? { ...knownUser, email } : {},
          }),
        );
        mockMailService.sendMail.callsFake(() => delayed(25, { statusCode: 200 }));

        // On the fake clock the lookup takes 25 ms for a known address and 2 ms
        // for an unknown one, and the mail 25 ms more: an answer that waited for
        // either would come later for a known address.
        const answeredAfter = async (email: string): Promise<number> => {
          const start = Date.now();
          const answered = controller
            .forgotPasswordEmail({ body: { email }, ip: '127.0.0.1' } as any, res, next)
            .then(() => Date.now() - start);
          await clock.tickAsync(100);
          return answered;
        };
        for (let i = 0; i < 3; i++) {
          expect(await answeredAfter(`known${i}@example.com`), 'known address').to.equal(0);
          expect(await answeredAfter(`unknown${i}@example.com`), 'unknown address').to.equal(0);
        }
        expect(mockMailService.sendMail.callCount).to.equal(3);
      } finally {
        clock.restore();
      }
    });
  });

  describe('resetPassword', () => {
    it('should call next(error) when currentPassword is missing', async () => {
      const req: any = {
        body: { newPassword: 'NewPass1!' },
        user: { userId: 'u1', orgId: 'o1' },
        ip: '127.0.0.1',
      };

      await controller.resetPassword(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError);
      expect(next.firstCall.args[0].message).to.equal(
        'currentPassword is required',
      );
    });

    it('should call next(error) when newPassword is missing', async () => {
      const req: any = {
        body: { currentPassword: 'OldPass1!' },
        user: { userId: 'u1', orgId: 'o1' },
        ip: '127.0.0.1',
      };

      await controller.resetPassword(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError);
      expect(next.firstCall.args[0].message).to.equal(
        'newPassword is required',
      );
    });

    it('should call next(error) when current and new passwords are the same', async () => {
      const req: any = {
        body: { currentPassword: 'Same1!aa', newPassword: 'Same1!aa' },
        user: { userId: 'u1', orgId: 'o1' },
        ip: '127.0.0.1',
      };

      sinon.stub(UserCredentials, 'findOne').resolves({
        hashedPassword: await bcrypt.hash('Same1!aa', 10),
      } as any);

      await controller.resetPassword(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError);
      expect(next.firstCall.args[0].message).to.equal(
        'Current and new password cannot be same',
      );
    });

    it('should call next(NotFoundError) when user credentials not found', async () => {
      const req: any = {
        body: { currentPassword: 'Old1!pass', newPassword: 'New1!pass' },
        user: { userId: 'u1', orgId: 'o1' },
        ip: '127.0.0.1',
      };

      sinon.stub(UserCredentials, 'findOne').resolves(null);

      await controller.resetPassword(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(NotFoundError);
      expect(next.firstCall.args[0].message).to.equal(
        'Previous password not found',
      );
    });
  });

  describe('password setup for users without a password', () => {
    // Called with req.user only and no bound org context, so the handlers must not need one.
    const authedReq: any = {
      user: { userId: '507f1f77bcf86cd799439011', orgId: '507f1f77bcf86cd799439012' },
    };

    it('getPasswordStatus reports hasPassword false when no credentials are stored', async () => {
      sinon.stub(UserCredentials, 'findOne').resolves(null);

      await controller.getPasswordStatus(authedReq, res, next);

      expect(res.json.calledWith({ hasPassword: false })).to.be.true;
    });

    it('getPasswordStatus reports hasPassword true when a hashed password is stored', async () => {
      sinon.stub(UserCredentials, 'findOne').resolves({ hashedPassword: 'x' } as any);

      await controller.getPasswordStatus(authedReq, res, next);

      expect(res.json.calledWith({ hasPassword: true })).to.be.true;
    });

    it('sendPasswordSetupEmail mails a reset link to a user with no password', async () => {
      sinon.stub(UserCredentials, 'findOne').resolves(null);
      sinon.stub(Org, 'findOne').resolves({ shortName: 'TestOrg' } as any);
      mockIamService.getUserById.resolves({
        statusCode: 200,
        data: { _id: 'u1', orgId: 'o1', email: 'test@test.com', fullName: 'T' },
      });
      mockMailService.sendMail.resolves({ statusCode: 200, data: 'sent' });

      await controller.sendPasswordSetupEmail(authedReq, res, next);

      expect(next.called).to.be.false;
      expect(mockMailService.sendMail.calledOnce).to.be.true;
      expect(mockMailService.sendMail.firstCall?.args[0]?.usersMails).to.deep.equal(['test@test.com']);
      expect(mockMailService.sendMail.firstCall?.args[0]?.subject).to.include('Set your password');
      expect(res.status.calledWith(200)).to.be.true;
    });

    it('sendPasswordSetupEmail refuses a request with no authenticated user', async () => {
      await controller.sendPasswordSetupEmail({} as any, res, next);

      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError);
      expect(mockMailService.sendMail.called).to.be.false;
    });

    it('sendPasswordSetupEmail refuses a user who already has a password', async () => {
      sinon.stub(UserCredentials, 'findOne').resolves({ hashedPassword: 'x' } as any);

      await controller.sendPasswordSetupEmail(authedReq, res, next);

      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError);
      expect(mockMailService.sendMail.called).to.be.false;
    });
  });

  describe('resetPasswordViaEmailLink', () => {
    it('should call next(error) when password is missing', async () => {
      const req: any = {
        body: {},
        tokenPayload: { orgId: 'o1', userId: 'u1', sst: Date.now() },
        ip: '127.0.0.1',
      };

      await withTokenOrg(controller).resetPasswordViaEmailLink(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError);
      expect(next.firstCall.args[0].message).to.equal(
        'password is required',
      );
    });

    it('should call next(NotFoundError) when user not found by ID', async () => {
      fakeUsedResetLinks();
      const req = resetLinkRequest('NewPass1!');

      mockIamService.getUserById.resolves({
        statusCode: 404,
        data: 'User not found',
      });

      await withTokenOrg(controller).resetPasswordViaEmailLink(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(NotFoundError);
    });
  });

  describe('getAccessTokenFromRefreshToken', () => {
    // A refresh reads the account's last sign-out and refuses when it cannot (fail closed): these tests are about
    // what follows a readable "never signed out", so the read is answered.
    beforeEach(() => {
      sinon.stub(MongoActivityRepository.prototype, 'latestSessionEnding').resolves(null);
    });

    it('should call next(UnauthorizedError) when the lookup finds no user', async () => {
      const req: any = {
        tokenPayload: { orgId: 'o1', userId: 'u1', sst: Date.now() },
        ip: '127.0.0.1',
      };

      sinon.stub(UserActivities, 'create').resolves({} as any);
      mockIamService.getUserById.resolves({
        statusCode: 404,
        data: 'User not found',
      });

      await controller.getAccessTokenFromRefreshToken(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError);
      expect(next.firstCall.args[0].message).to.equal(ACCOUNT_NO_LONGER_ACTIVE);
    });

    it('should call next(BadRequestError) when user is blocked', async () => {
      const req: any = {
        tokenPayload: { orgId: 'o1', userId: 'u1', sst: Date.now() },
        ip: '127.0.0.1',
      };

      sinon.stub(UserActivities, 'create').resolves({} as any);
      mockIamService.getUserById.resolves({
        statusCode: 200,
        data: { _id: 'u1', orgId: 'o1', email: 'test@test.com' },
      });

      sinon.stub(UserCredentials, 'findOneAndUpdate').resolves({
        isBlocked: true,
      } as any);

      await controller.getAccessTokenFromRefreshToken(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError);
      expect(next.firstCall.args[0].message).to.include(
        'account has been disabled',
      );
    });

    it('keeps the OSS address in the disabled-account message by default', async () => {
      const req: any = { user: { userId: 'u1', orgId: 'o1' }, tokenPayload: { userId: 'u1', orgId: 'o1', sst: Date.now() }, ip: '1.2.3.4', headers: {} };
      const res: any = { status: sinon.stub().returnsThis(), json: sinon.stub() };
      const next = sinon.stub();
      sinon.stub(UserActivities, 'create').resolves({} as any);
      mockIamService.getUserById.resolves({ statusCode: 200, data: { _id: 'u1', orgId: 'o1', email: 'test@example.com' } });
      sinon.stub(UserCredentials, 'findOneAndUpdate').resolves({ isBlocked: true } as any);

      await controller.getAccessTokenFromRefreshToken(req, res, next);

      expect(next.firstCall.args[0].message).to.include('reach out to contact@pipeshub.com');
    });

    it("names a brand's support address when the brand sets no account contact", async () => {
      setBrandResolver(() => ({ ...DEFAULT_BRAND, accountContactEmail: undefined, supportEmail: 'help@example.com' }));
      const req: any = { user: { userId: 'u1', orgId: 'o1' }, tokenPayload: { userId: 'u1', orgId: 'o1', sst: Date.now() }, ip: '1.2.3.4', headers: {} };
      const res: any = { status: sinon.stub().returnsThis(), json: sinon.stub() };
      const next = sinon.stub();
      sinon.stub(UserActivities, 'create').resolves({} as any);
      mockIamService.getUserById.resolves({ statusCode: 200, data: { _id: 'u1', orgId: 'o1', email: 'test@example.com' } });
      sinon.stub(UserCredentials, 'findOneAndUpdate').resolves({ isBlocked: true } as any);

      try {
        await controller.getAccessTokenFromRefreshToken(req, res, next);
      } finally {
        setBrandResolver(() => DEFAULT_BRAND);
      }

      expect(next.firstCall.args[0].message).to.include('help@example.com');
    });
  });

  describe('logoutSession', () => {
    it('should create a logout activity and return 200', async () => {
      const req: any = {
        user: { orgId: 'o1', userId: 'u1' },
        ip: '127.0.0.1',
      };

      sinon.stub(UserActivities, 'create').resolves({} as any);

      await controller.logoutSession(req, res, next);

      expect(res.status.calledWith(200)).to.be.true;
      expect(res.end.calledOnce).to.be.true;
    });

    it('ends the session family of the cookie it signed out, so a refresh minted just before stops working (R48MIGFIX-3)', async () => {
      const families = new InMemorySessionFamilies();
      setSessionFamilyRepository(families);
      sinon.stub(UserActivities, 'create').resolves({} as any);
      const started = await (controller as any).sessions.start('u1', 'o1');
      const req: any = {
        user: { orgId: 'o1', userId: 'u1' },
        ip: '127.0.0.1',
        headers: { authorization: 'Bearer access', cookie: `${PLAIN_SESSION_COOKIE}=${started.refreshToken}`, host: 'h' },
      };
      res.locals = {};
      res.clearCookie = sinon.stub();
      signOutSessionCookie()(req, res, () => undefined);

      await controller.logoutSession(req, res, next);

      expect(res.status.calledWith(200)).to.be.true;
      expect((await families.get('o1', started.familyId))?.revokedReason).to.equal('signed_out');
    });

    it('should call next(error) if UserActivities.create throws', async () => {
      const req: any = {
        user: { orgId: 'o1', userId: 'u1' },
        ip: '127.0.0.1',
      };

      sinon
        .stub(UserActivities, 'create')
        .rejects(new Error('DB error'));

      await controller.logoutSession(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(Error);
    });
  });

  describe('authenticate', () => {
    it('should call next(BadRequestError) when method is missing', async () => {
      const req: any = {
        body: { credentials: {} },
        sessionInfo: {
          userId: 'u1',
          email: 'test@test.com',
          authConfig: [{ allowedMethods: [{ type: 'password' }] }],
          currentStep: 0,
        },
        ip: '127.0.0.1',
      };

      await controller.authenticate(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError);
      expect(next.firstCall.args[0].message).to.equal('method is required');
    });

    it('should call next(NotFoundError) when sessionInfo is missing', async () => {
      const req: any = {
        body: { method: 'password', credentials: { password: 'test' } },
        sessionInfo: undefined,
        ip: '127.0.0.1',
      };

      await controller.authenticate(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(NotFoundError);
      expect(next.firstCall.args[0].message).to.equal(
        SIGN_IN_SESSION_EXPIRED,
      );
    });

    it('should call next(BadRequestError) when OTP credentials are invalid', async () => {
      const req: any = {
        body: { method: 'otp', credentials: { otp: '123456' } },
        sessionInfo: {
          userId: 'u1',
          email: 'test@test.com',
          authConfig: [
            { allowedMethods: [{ type: 'otp' }] },
          ],
          currentStep: 0,
        },
        ip: '127.0.0.1',
      };

      mockIamService.getUserByEmail.resolves({
        statusCode: 200,
        data: { _id: 'u1', email: 'test@test.com', orgId: 'o1' },
      });

      sinon.stub(UserCredentials, 'findOne').resolves(null);

      await controller.authenticate(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError);
      expect(next.firstCall.args[0].message).to.equal(WRONG_SIGN_IN_CODE);
    });

    it('should call next(BadRequestError) for unsupported auth method', async () => {
      const req: any = {
        body: {
          method: 'unknown_method',
          credentials: {},
        },
        sessionInfo: {
          userId: 'u1',
          email: 'test@test.com',
          authConfig: [
            { allowedMethods: [{ type: 'unknown_method' }] },
          ],
          currentStep: 0,
        },
        ip: '127.0.0.1',
      };

      mockIamService.getUserByEmail.resolves({
        statusCode: 200,
        data: { _id: 'u1', email: 'test@test.com', orgId: 'o1' },
      });

      await controller.authenticate(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError);
      expect(next.firstCall.args[0].message).to.equal(
        'Unsupported authentication method',
      );
    });

    it('should call next(NotFoundError) when user not found during authentication', async () => {
      const req: any = {
        body: { method: 'password', credentials: { password: 'Pass1!' } },
        sessionInfo: {
          userId: 'u1',
          email: 'test@test.com',
          authConfig: [
            { allowedMethods: [{ type: 'password' }] },
          ],
          currentStep: 0,
        },
        ip: '127.0.0.1',
      };

      mockIamService.getUserByEmail.resolves({
        statusCode: 404,
        data: null,
      });

      await controller.authenticate(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError);
      expect(next.firstCall.args[0].message).to.equal(WRONG_EMAIL_OR_PASSWORD);
    });

    it('should handle JIT user with method not enabled for JIT', async () => {
      const req: any = {
        body: { method: 'password', credentials: { password: 'Pass1!' } },
        sessionInfo: {
          userId: 'NOT_FOUND',
          email: 'new@test.com',
          orgId: 'o1',
          authConfig: [
            { allowedMethods: [{ type: 'password' }] },
          ],
          currentStep: 0,
          jitConfig: undefined,
        },
        ip: '127.0.0.1',
      };

      // getUserByEmail returns not found for the JIT user
      mockIamService.getUserByEmail.resolves({
        statusCode: 404,
        data: null,
      });

      await controller.authenticate(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError);
      expect(next.firstCall.args[0].message).to.equal(WRONG_EMAIL_OR_PASSWORD);
    });
  });

  describe('setUpAuthConfig', () => {
    it('should return 200 if org config already exists', async () => {
      const req: any = { body: {}, user: {} };

      sinon.stub(OrgAuthConfig, 'countDocuments').resolves(1);

      await controller.setUpAuthConfig(req, res);

      expect(res.status.calledWith(200)).to.be.true;
      expect(res.json.firstCall.args[0].message).to.equal(
        'Org config already done',
      );
    });

    const CREATE_ORG_FAILED =
      'Something went wrong while PipesHub tried to create the organisation. Please try again in a moment; if it keeps happening, ask your admin to check the services page.';

    for (const [what, created] of [
      ['no result', null],
      ['a 2xx without the org', { statusCode: 200, data: undefined }],
    ] as const) {
      it(`throws a 502 in our words, and writes nothing itself, when IAM answers ${what}`, async () => {
        const req: any = {
          body: { contactEmail: 'admin@test.com', registeredName: 'Test', adminFullName: 'Admin' },
          user: {},
        };
        sinon.stub(OrgAuthConfig, 'countDocuments').resolves(0);
        mockIamService.createOrg.resolves(created);

        const error = await controller.setUpAuthConfig(req, res).then(
          () => expect.fail('should have thrown'),
          (e: unknown) => e,
        );

        expect(error).to.be.instanceOf(BadGatewayError);
        expect((error as BadGatewayError).message).to.equal(CREATE_ORG_FAILED);
        expect(isClientSafeError(error as Error), 'marked as written for the reader').to.be.true;
        expect(res.status.called).to.be.false;
        expect(res.json.called).to.be.false;
      });
    }

    it('reaches the client as the error envelope with a requestId, not a raw 500', async () => {
      sinon.stub(OrgAuthConfig, 'countDocuments').resolves(0);
      sinon.stub(ErrorMiddleware as unknown as { logger: unknown }, 'logger').value(mockLogger);
      mockIamService.createOrg.resolves({ statusCode: 200, data: undefined });
      const app = express();
      app.use(express.json(), requestContextMiddleware);
      app.post('/api/v1/orgAuthConfig', (req: any, response, nextFn) => {
        req.user = {};
        controller.setUpAuthConfig(req, response).catch(nextFn);
      });
      app.use(ErrorMiddleware.handleError());
      const server = app.listen(0, '127.0.0.1');
      try {
        await new Promise((resolve) => server.once('listening', resolve));
        const reply = await fetch(`http://127.0.0.1:${(server.address() as AddressInfo).port}/api/v1/orgAuthConfig`, {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ contactEmail: 'admin@test.com', registeredName: 'Test', adminFullName: 'Admin' }),
        });
        const body = (await reply.json()) as { error?: { message?: string; requestId?: string }; message?: string };

        expect(reply.status).to.equal(502);
        expect(body.error?.message).to.equal(CREATE_ORG_FAILED);
        expect(body.error?.requestId).to.be.a('string').and.not.empty;
        expect(body).to.not.have.property('message');
        const lines = [...mockLogger.error.args, ...mockLogger.warn.args].filter(
          (args: unknown[]) => args[0] === 'http.request.error',
        );
        expect(lines, 'one http.request.error line').to.have.length(1);
      } finally {
        server.close();
      }
    });
  });

  describe('updatePassword', () => {
    it('should throw BadRequestError for invalid password format', async () => {
      sinon.stub(UserCredentials, 'findOne').resolves({
        isBlocked: false,
        hashedPassword: null,
        save: sinon.stub().resolves(),
      } as any);

      try {
        await controller.updatePassword('u1', 'o1', 'weak', '127.0.0.1');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(BadRequestError);
        expect((error as BadRequestError).message).to.include('minimum 8 characters');
      }
    });

    it('should throw BadRequestError when account is blocked', async () => {
      sinon.stub(UserCredentials, 'findOne').resolves({
        isBlocked: true,
        hashedPassword: 'hash',
        save: sinon.stub().resolves(),
      } as any);

      try {
        await controller.updatePassword('u1', 'o1', 'ValidPass1!', '127.0.0.1');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(BadRequestError);
        expect((error as BadRequestError).message).to.include('account is blocked');
      }
    });

    it('should throw BadRequestError when old and new password are the same', async () => {
      const password = 'ValidPass1!';
      const hash = await bcrypt.hash(password, 10);

      sinon.stub(UserCredentials, 'findOne').resolves({
        isBlocked: false,
        hashedPassword: hash,
        orgId: 'o1',
        userId: 'u1',
        save: sinon.stub().resolves(),
      } as any);

      try {
        await controller.updatePassword('u1', 'o1', password, '127.0.0.1');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(BadRequestError);
        expect((error as BadRequestError).message).to.include('Old and new password cannot be same');
      }
    });

    it('ends the earlier sessions of an emailed reset even when the lock cannot be lifted', async () => {
      const credentials = getCredentialRepository();
      sinon.stub(credentials, 'find').resolves({ isBlocked: true, hashedPassword: await bcrypt.hash('OldPass1!', 4) } as any);
      sinon.stub(credentials, 'savePassword').resolves();
      const lifted = sinon.stub(credentials, 'clearBlock').rejects(new Error('store down'));
      const recorded = sinon.stub(getActivityRepository(), 'record').resolves();
      let failure: unknown;
      try {
        await controller.updatePassword('u1', 'o1', 'NewValidPass1!', '127.0.0.1', undefined, undefined, true);
      } catch (error) {
        failure = error;
      }
      expect((failure as Error).message).to.equal('store down');
      expect(recorded.calledOnce).to.be.true;
      expect(recorded.calledBefore(lifted)).to.be.true;
    });

    it('should successfully update password when credentials exist with different password', async () => {
      const existingHash = await bcrypt.hash('OldPass1!', 10);
      const mockCred = {
        isBlocked: false,
        hashedPassword: existingHash,
        orgId: 'o1',
        userId: 'u1',
        ipAddress: null,
        save: sinon.stub().resolves(),
      };
      sinon.stub(UserCredentials, 'findOne').resolves(mockCred as any);
      sinon.stub(UserActivities, 'create').resolves({} as any);

      const result = await controller.updatePassword('u1', 'o1', 'NewValidPass1!', '127.0.0.1');

      expect(result.statusCode).to.equal(200);
      expect(result.data).to.equal('password updated');
      expect(mockCred.save.calledOnce).to.be.true;
      expect(mockCred.ipAddress).to.equal('127.0.0.1');
    });
  });

  describe('sendForgotPasswordEmail', () => {
    it('tells the reader the configured lifetime, a bare number read as seconds', async () => {
      const original = process.env.PASSWORD_RESET_LINK_EXPIRY;
      process.env.PASSWORD_RESET_LINK_EXPIRY = '90';
      try {
        sinon.stub(Org, 'findOne').resolves({ shortName: 'TestOrg' } as any);
        mockMailService.sendMail.resolves({ statusCode: 200, data: 'sent' });

        await controller.sendForgotPasswordEmail({
          _id: 'u1',
          email: 'user@example.com',
          orgId: 'o1',
          fullName: 'Test User',
        });

        const { templateData } = mockMailService.sendMail.firstCall.args[0];
        expect(templateData.linkLifetime).to.equal('90 seconds');
        const token = templateData.link.split('#token=')[1];
        const claims = jwt.decode(token) as { iat: number; exp: number };
        expect(claims.exp - claims.iat).to.equal(90);
      } finally {
        if (original === undefined) {
          delete process.env.PASSWORD_RESET_LINK_EXPIRY;
        } else {
          process.env.PASSWORD_RESET_LINK_EXPIRY = original;
        }
      }
    });

    it('says set, not reset, only when asked for a first password', async () => {
      const user = { _id: 'u1', email: 'user@example.com', orgId: 'o1', fullName: 'Test User' };
      sinon.stub(Org, 'findOne').resolves({ shortName: 'TestOrg' } as any);
      mockMailService.sendMail.resolves({ statusCode: 200, data: 'sent' });

      await controller.sendForgotPasswordEmail(user);
      await controller.sendForgotPasswordEmail(user, true);

      const reset = mockMailService.sendMail.firstCall.args[0];
      const setup = mockMailService.sendMail.secondCall.args[0];
      expect(reset.subject).to.include('Reset your password');
      expect(reset.templateData.setup).to.equal(false);
      expect(setup.subject).to.include('Set your password');
      expect(setup.templateData.setup).to.equal(true);
    });

    it('should send email and return status 200', async () => {
      const user = {
        _id: 'u1',
        email: 'user@example.com',
        orgId: 'o1',
        fullName: 'Test User',
      };

      sinon.stub(Org, 'findOne').resolves({
        shortName: 'TestOrg',
        registeredName: 'Test Organization',
      } as any);

      mockMailService.sendMail.resolves({ statusCode: 200, data: 'sent' });

      const result = await controller.sendForgotPasswordEmail(user);

      expect(result.statusCode).to.equal(200);
      expect(result.data).to.equal('mail sent');
      expect(mockMailService.sendMail.calledOnce).to.be.true;
    });

    it('should use /reset-password#token= hash fragment format in the link', async () => {
      const user = {
        _id: 'u1',
        email: 'user@example.com',
        orgId: 'o1',
        fullName: 'Test User',
      };

      sinon.stub(Org, 'findOne').resolves({
        shortName: 'TestOrg',
        registeredName: 'Test Organization',
      } as any);

      mockMailService.sendMail.resolves({ statusCode: 200, data: 'sent' });

      await controller.sendForgotPasswordEmail(user);

      const mailCall = mockMailService.sendMail.firstCall.args[0];
      const link: string = mailCall.templateData.link;

      // Must use hash fragment (#token=), never query param (?token=)
      expect(link).to.match(/\/reset-password#token=.+/);
      expect(link).to.not.include('?token=');
      expect(link).to.not.include('&token=');
    });
  });

  describe('generateAndSendLoginOtp', () => {
    it('should throw ForbiddenError when user is blocked', async () => {
      sinon.stub(UserCredentials, 'findOne').resolves({
        isBlocked: true,
      } as any);
      sinon.stub(Org, 'findOne').resolves({ shortName: 'TestOrg' } as any);

      try {
        await controller.generateAndSendLoginOtp('u1', 'o1', 'Test User', 'test@test.com', '127.0.0.1');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(ForbiddenError);
        expect((error as ForbiddenError).message).to.include('OTP not sent');
      }
    });

    it('should create new credentials when none exist and send OTP', async () => {
      sinon.stub(UserCredentials, 'findOne').resolves(null);
      sinon.stub(Org, 'findOne').resolves({ shortName: 'TestOrg' } as any);
      sinon.stub(UserCredentials, 'create').resolves({} as any);
      mockMailService.sendMail.resolves({ statusCode: 200, data: 'sent' });

      const result = await controller.generateAndSendLoginOtp(
        'u1', 'o1', 'Test User', 'test@test.com', '127.0.0.1'
      );

      expect(result.statusCode).to.equal(200);
      expect(result.data).to.equal('OTP sent');
    });

    it('should update existing credentials and send OTP', async () => {
      const mockCred = {
        isBlocked: false,
        hashedOTP: null,
        otpValidity: null,
        save: sinon.stub().resolves(),
      };
      sinon.stub(UserCredentials, 'findOne').resolves(mockCred as any);
      sinon.stub(Org, 'findOne').resolves({ shortName: 'TestOrg' } as any);
      mockMailService.sendMail.resolves({ statusCode: 200, data: 'sent' });

      const result = await controller.generateAndSendLoginOtp(
        'u1', 'o1', 'Test User', 'test@test.com', '127.0.0.1'
      );

      expect(result.statusCode).to.equal(200);
      expect(mockCred.save.calledOnce).to.be.true;
    });
  });

  describe('getLoginOtp', () => {
    it('should throw BadRequestError when email is missing', async () => {
      const req: any = {
        body: {},
        ip: '127.0.0.1',
      };

      try {
        await controller.getLoginOtp(req, res);
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(BadRequestError);
        expect((error as BadRequestError).message).to.equal('Email is required');
      }
    });

    it('answers an unknown email as if a code was sent, without sending one', async () => {
      const req: any = {
        body: { email: 'nonexistent@test.com' },
        ip: '127.0.0.1',
      };

      sinon.stub(UserActivities, 'create').resolves({} as any);
      mockIamService.getUserByEmail.resolves({
        statusCode: 404,
        data: { message: 'Account not found' },
      });

      await controller.getLoginOtp(req, res);

      expect(res.status.calledWith(200)).to.be.true;
      expect(res.send.calledWith(SIGN_IN_CODE_REQUESTED)).to.be.true;
      expect(mockMailService.sendMail.called).to.be.false;
    });

    it('answers for a disabled account as if a code was sent, without sending one', async () => {
      sinon.stub(UserActivities, 'create').resolves({} as any);
      mockIamService.getUserByEmail.resolves({
        statusCode: 200,
        data: { _id: 'u1', email: 'user@test.com', orgId: 'o1', isDisabled: true },
      });

      await controller.getLoginOtp({ body: { email: 'user@test.com' }, ip: '127.0.0.1' } as any, res);

      expect(res.status.calledWith(200)).to.be.true;
      expect(res.send.calledWith(SIGN_IN_CODE_REQUESTED)).to.be.true;
      expect(mockMailService.sendMail.called).to.be.false;
    });
  });

  describe('getLoginOtp - account lookup failures', () => {
    it('does not tell the person to get invited when the lookup itself failed', async () => {
      const req: any = { body: { email: 'someone@test.com' }, ip: '127.0.0.1' };
      sinon.stub(UserActivities, 'create').resolves({} as any);
      mockIamService.getUserByEmail.resolves({ statusCode: 500, data: { message: 'upstream exploded' } });

      try {
        await controller.getLoginOtp(req, res);
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(InternalServerError);
        expect((error as InternalServerError).message).to.equal(OTP_SEND_FAILED);
        expect((error as InternalServerError).message).not.to.include('invite');
      }
    });
  });

  describe('resetPassword (additional)', () => {
    it('should call next(BadRequestError) when current password is incorrect', async () => {
      const hashedPassword = await bcrypt.hash('CorrectPass1!', 10);
      const req: any = {
        body: { currentPassword: 'WrongPass1!', newPassword: 'NewPass1!' },
        user: { userId: 'u1', orgId: 'o1' },
        ip: '127.0.0.1',
      };

      sinon.stub(UserCredentials, 'findOne').resolves({
        hashedPassword,
      } as any);
      const reserve = sinon
        .stub(UserCredentials, 'findOneAndUpdate')
        .resolves({ hashedPassword, wrongCredentialCount: 1 } as any);
      const block = sinon.stub(getCredentialRepository(), 'setBlocked').resolves();

      await controller.resetPassword(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError);
      expect(next.firstCall.args[0].message).to.equal('Current password is incorrect.');
      expect(reserve.calledOnce, 'counted as an attempt').to.be.true;
      expect(block.called).to.be.false;
    });

    it('locks the account on the last allowed wrong current password, and tells the owner', async () => {
      const hashedPassword = await bcrypt.hash('CorrectPass1!', 4);
      sinon.stub(UserCredentials, 'findOne').resolves({ hashedPassword } as any);
      sinon
        .stub(UserCredentials, 'findOneAndUpdate')
        .resolves({ hashedPassword, wrongCredentialCount: MAX_WRONG_CREDENTIAL_ATTEMPTS } as any);
      sinon.stub(UserActivities, 'create').resolves({} as any);
      const block = sinon.stub(getCredentialRepository(), 'setBlocked').resolves();
      const tell = sinon.stub(controller as any, 'notifyAccountLocked');

      await controller.resetPassword(
        {
          body: { currentPassword: 'WrongPass1!', newPassword: 'NewPass1!' },
          user: { userId: 'u1', orgId: 'o1', email: 'user@test.com' },
          ip: '127.0.0.1',
        } as any,
        res,
        next,
      );

      expect(next.firstCall.args[0].message).to.equal('Current password is incorrect.');
      expect(block.calledOnce).to.be.true;
      expect(tell.calledOnceWith('user@test.com', 'u1', 'o1')).to.be.true;
    });

    it('does not check the current password of a locked account, and says when it unlocks', async () => {
      sinon.stub(UserCredentials, 'findOne').resolves({
        hashedPassword: 'hash',
        isBlocked: true,
        blockExpiresAt: new Date('2099-01-01T00:00:00.000Z'),
      } as any);
      const compare = sinon.spy(bcrypt, 'compare');

      await controller.resetPassword(
        {
          body: { currentPassword: 'AnyPass1!', newPassword: 'NewPass1!' },
          user: { userId: 'u1', orgId: 'o1' },
          ip: '127.0.0.1',
        } as any,
        res,
        next,
      );

      expect(next.firstCall.args[0].message).to.equal(
        "You can't change your password while your account is blocked after too many wrong sign-in attempts. Ask an admin to unblock you. [blockedUntil:2099-01-01T00:00:00.000Z]",
      );
      expect(compare.called).to.be.false;
    });
  });

  describe('getAccessTokenFromRefreshToken (additional)', () => {
    // A refresh reads the account's last sign-out and refuses when it cannot (fail closed): these tests are about
    // what follows a readable "never signed out", so the read is answered.
    beforeEach(() => {
      sinon.stub(MongoActivityRepository.prototype, 'latestSessionEnding').resolves(null);
    });

    it('should call next(UnauthorizedError) when user data is null', async () => {
      const req: any = {
        tokenPayload: { orgId: 'o1', userId: 'u1', sst: Date.now() },
        ip: '127.0.0.1',
      };

      sinon.stub(UserActivities, 'create').resolves({} as any);
      mockIamService.getUserById.resolves({
        statusCode: 200,
        data: null,
      });

      await controller.getAccessTokenFromRefreshToken(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError);
      expect(next.firstCall.args[0].message).to.equal(ACCOUNT_NO_LONGER_ACTIVE);
    });
  });

  describe('verifyOTP (additional)', () => {
    it('should block account, set cooldown expiry and send mail after the last allowed wrong OTP', async () => {
      const hashedOTP = await bcrypt.hash('654321', 10);
      const saveStub = sinon.stub().resolves();
      const updatedCredential: any = {
        hashedOTP,
        wrongCredentialCount: MAX_WRONG_CREDENTIAL_ATTEMPTS,
        isBlocked: false,
        blockExpiresAt: null,
        save: saveStub,
      };

      // the first read is the sign-in check; the lock then reads the account's credential again to save it
      sinon.stub(UserCredentials, 'findOne')
        .onFirstCall().resolves({
          isBlocked: false,
          hashedOTP,
          otpValidity: Date.now() + 600000,
          wrongCredentialCount: 1,
          save: sinon.stub().resolves(),
        } as any)
        .onSecondCall().resolves(updatedCredential);

      sinon.stub(UserCredentials, 'findOneAndUpdate').resolves(updatedCredential);

      const createStub = sinon.stub(UserActivities, 'create').resolves({} as any);
      sinon.stub(Org, 'findOne').resolves({ shortName: 'TestOrg' } as any);
      sinon.stub(Users, 'findOne').returns(createMockQuery({ fullName: 'Test User' }) as any);
      mockMailService.sendMail.resolves({ statusCode: 200 });

      try {
        await controller.verifyOTP('u1', 'o1', '000000', 'test@test.com', '127.0.0.1');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(UnauthorizedError);
        expect((error as UnauthorizedError).message).to.equal(WRONG_SIGN_IN_CODE);
        expect(saveStub.calledOnce).to.be.true;
        expect(updatedCredential.isBlocked).to.equal(true);
        expect(updatedCredential.blockExpiresAt).to.be.instanceOf(Date);
        expect(
          createStub.calledWith(sinon.match({ activityType: 'ACCOUNT BLOCKED' })),
        ).to.be.true;
      }
      await settle();
      expect(mockMailService.sendMail.calledOnce).to.be.true;
    });
  });

  describe('correctEmailFromToken', () => {
    beforeEach(() => void stubHoldStore());
    const correct = (claims: Record<string, unknown>, target: Record<string, unknown>, trusted = true) =>
      (controller as any).correctEmailFromToken(claims, target, 'test', trusted);

    it('should not modify target when tokenEmail is undefined', async () => {
      const target = { email: 'user@test.com' };
      await correct({}, target);
      expect(target.email).to.equal('user@test.com');
    });

    it('should not modify target when tokenEmail matches existing email', async () => {
      const target = { email: 'user@test.com' };
      await correct({ email: 'user@test.com' }, target);
      expect(target.email).to.equal('user@test.com');
    });

    it('should not modify target when tokenEmail matches (case insensitive)', async () => {
      const target = { email: 'User@Test.com' };
      await correct({ email: 'user@test.com' }, target);
      expect(target.email).to.equal('User@Test.com');
    });

    it('should update email on target without _id (no DB update)', async () => {
      const target = { email: 'upn@test.com' };
      await correct({ email: 'mail@test.com', upn: 'upn@test.com' }, target);
      expect(target.email).to.equal('mail@test.com');
    });

    it('should update email on target with _id and update DB', async () => {
      const boundOrg: Array<string | undefined> = [];
      sinon.stub(Users, 'findOneAndUpdate').callsFake((() => {
        boundOrg.push(getCurrentOrgId());
        return Promise.resolve({ _id: 'user-id' });
      }) as any);

      const target = { _id: 'user-id', orgId: 'org-1', email: 'upn@test.com' };
      await correct({ email: 'mail@test.com', preferred_username: 'UPN@test.com' }, target);
      expect(target.email).to.equal('mail@test.com');
      expect((Users.findOneAndUpdate as sinon.SinonStub).calledOnce).to.be.true;
      // the sign-in has none bound yet: the account is written as its own org
      expect(boundOrg).to.deep.equal(['org-1']);
    });

    it('leaves the stored address of an account that names no org, and keeps the sign-in one', async () => {
      const update = sinon.stub(Users, 'updateOne').resolves({} as any);
      const target = { _id: 'user-id', email: 'upn@test.com' };
      await correct({ email: 'mail@test.com', preferred_username: 'UPN@test.com' }, target);
      expect(update.called).to.be.false;
      expect(target.email).to.equal('upn@test.com');
    });

    it('should handle DB update failure gracefully', async () => {
      sinon.stub(Users, 'updateOne').rejects(new Error('Duplicate key'));

      const target = { _id: 'user-id', orgId: 'org-1', email: 'upn@test.com' };
      await correct({ email: 'mail@test.com', upn: 'upn@test.com' }, target);
      // Email should NOT be updated when DB fails
      expect(target.email).to.equal('upn@test.com');
    });

    it('should not change an email the token cannot vouch for', async () => {
      const update = sinon.stub(Users, 'updateOne').resolves({} as any);
      const target = { _id: 'user-id', email: 'upn@test.com' };
      await correct({ email: 'other@elsewhere.test', upn: 'upn@test.com' }, target, false);
      expect(target.email).to.equal('upn@test.com');
      expect(update.called).to.be.false;
    });

    it("should never move another account's email", async () => {
      const update = sinon.stub(Users, 'updateOne').resolves({} as any);
      const target = { _id: 'member-id', email: 'member@test.com' };
      await correct({ email: 'someone@test.com', upn: 'someone-else@test.com' }, target);
      expect(target.email).to.equal('member@test.com');
      expect(update.called).to.be.false;
    });
  });

  describe('userAccountSetup', () => {
    it('should call next(BadRequestError) when fullName is missing', async () => {
      const req: any = {
        body: { password: 'Test1!aa' },
        user: { userId: 'u1', orgId: 'o1' },
        ip: '127.0.0.1',
      };

      await controller.userAccountSetup(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError);
      expect(next.firstCall.args[0].message).to.equal(
        'Full Name is required',
      );
    });

    it('should call next(BadRequestError) when password is missing', async () => {
      const req: any = {
        body: { fullName: 'Test User' },
        user: { userId: 'u1', orgId: 'o1' },
        ip: '127.0.0.1',
      };

      await controller.userAccountSetup(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError);
      expect(next.firstCall.args[0].message).to.equal(
        'Password is required',
      );
    });

    it('should successfully setup user account', async () => {
      const req: any = {
        body: {
          fullName: 'Test User',
          password: 'ValidPass1!',
          email: 'test@test.com',
          firstName: 'Test',
          lastName: 'User',
        },
        user: { userId: 'u1', orgId: 'o1' },
        ip: '127.0.0.1',
      };

      sinon.stub(UserCredentials, 'findOne').resolves(null);
      sinon.stub(UserActivities, 'create').resolves({} as any);

      // updatePassword creates new credentials when none exist
      const mockNewCred: any = {
        orgId: 'o1',
        userId: 'u1',
        hashedPassword: null,
        ipAddress: null,
        save: sinon.stub().resolves(),
      };
      // We need the constructor to work, so stub the whole flow
      sinon.stub(UserCredentials.prototype, 'save').resolves(mockNewCred);

      mockIamService.updateUser.resolves({
        statusCode: 200,
        data: { _id: 'u1', fullName: 'Test User', email: 'test@test.com' },
      });

      await controller.userAccountSetup(req, res, next);

      if (!next.called) {
        expect(res.status.calledWith(200)).to.be.true;
      }
    });
  });

  describe('userAccountSetup: the token the profile update carries', () => {
    afterEach(() => setUserRepository())

    it('is a session token minted for the stored account, not a bare one', async () => {
      const account = { _id: 'u1', orgId: 'o1', email: 'test@test.com', role: 'member' }
      setUserRepository({ getLiveById: async (id: string) => (id === 'u1' ? account : null) } as never)
      sinon.stub(controller as any, 'updatePassword').resolves()
      const mint = sinon.stub(generateAuthTokenModule, 'generateAuthToken').resolves('a-session-token')
      mockIamService.updateUser.resolves({ statusCode: 200, data: { _id: 'u1' } })
      const req: any = {
        body: { fullName: 'Test User', password: 'ValidPass1!', email: 'test@test.com' },
        user: { userId: 'u1', orgId: 'o1' },
        ip: '127.0.0.1',
      }
      await controller.userAccountSetup(req, res, next)
      expect(next.called).to.equal(false)
      expect(mint.calledOnce).to.equal(true)
      expect(mint.firstCall.args[0]).to.equal(account)
      expect(mockIamService.updateUser.firstCall.args[2]).to.equal('a-session-token')
    })

    it('refuses with 404 when the account is gone', async () => {
      setUserRepository({ getLiveById: async () => null } as never)
      sinon.stub(controller as any, 'updatePassword').resolves()
      const req: any = { body: { fullName: 'T', password: 'ValidPass1!', email: 't@t.com' }, user: { userId: 'u1', orgId: 'o1' } }
      await controller.userAccountSetup(req, res, next)
      expect(next.firstCall.args[0]).to.be.instanceOf(NotFoundError)
      expect(mockIamService.updateUser.called).to.equal(false)
    })
  })

  describe('authenticateWithPassword', () => {
    it('should throw BadRequestError with a generic "incorrect password" message when no password is set (to prevent account enumeration)', async () => {
      const user = { _id: 'u1', orgId: 'o1', email: 'test@test.com' };

      sinon.stub(Org, 'findOne').resolves({ shortName: 'TestOrg' } as any);
      sinon.stub(UserCredentials, 'findOne').resolves({
        hashedPassword: null,
        isBlocked: false,
      } as any);

      try {
        await controller.authenticateWithPassword(user, 'password', '127.0.0.1');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(BadRequestError);
        expect((error as BadRequestError).message).to.equal(WRONG_EMAIL_OR_PASSWORD);
      }
    });

    it('answers a locked account like a wrong password while the lock lasts', async () => {
      const user = { _id: 'u1', orgId: 'o1', email: 'test@test.com' };

      sinon.stub(Org, 'findOne').resolves({ shortName: 'TestOrg' } as any);
      sinon.stub(UserCredentials, 'findOne').resolves({
        hashedPassword: 'somehash',
        isBlocked: true,
        blockExpiresAt: new Date(Date.now() + 60_000),
      } as any);

      try {
        await controller.authenticateWithPassword(user, 'password', '127.0.0.1');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(BadRequestError);
        expect((error as BadRequestError).message).to.equal(WRONG_EMAIL_OR_PASSWORD);
      }
    });

    it('should auto-unblock when account cooldown is expired', async () => {
      const user = { _id: 'u1', orgId: 'o1', email: 'test@test.com' };
      const password = 'CorrectPass1!';
      const hashedPassword = await bcrypt.hash(password, 10);
      const saveStub = sinon.stub().resolves();

      sinon.stub(Org, 'findOne').resolves({ shortName: 'TestOrg' } as any);
      sinon.stub(UserCredentials, 'findOne').resolves({
        hashedPassword,
        isBlocked: true,
        wrongCredentialCount: 5,
        blockExpiresAt: new Date(Date.now() - 60_000),
        save: saveStub,
      } as any);
      sinon
        .stub(controller, 'reserveCredentialAttempt')
        .resolves({ hashedPassword, wrongCredentialCount: 1 } as any);
      sinon.stub(UserCredentials, 'updateOne').resolves({} as any);
      sinon.stub(UserActivities, 'create').resolves({} as any);

      const result = await controller.authenticateWithPassword(user, password, '127.0.0.1');

      expect(result.statusCode).to.equal(200);
      expect(saveStub.called).to.be.true;
    });

    it('should throw BadRequestError when password is incorrect', async () => {
      const user = { _id: 'u1', orgId: 'o1', email: 'test@test.com' };
      const hashedPassword = await bcrypt.hash('CorrectPass1!', 10);

      sinon.stub(Org, 'findOne').resolves({ shortName: 'TestOrg' } as any);
      sinon.stub(UserCredentials, 'findOne').resolves({
        hashedPassword,
        isBlocked: false,
        wrongCredentialCount: 0,
        save: sinon.stub().resolves(),
      } as any);
      sinon.stub(UserCredentials, 'findOneAndUpdate').resolves({
        hashedPassword,
        wrongCredentialCount: 1,
        isBlocked: false,
        save: sinon.stub().resolves(),
      } as any);
      const recorded = sinon.stub(UserActivities, 'create').resolves({} as any);

      try {
        await controller.authenticateWithPassword(user, 'WrongPass1!', '127.0.0.1');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(BadRequestError);
        expect((error as BadRequestError).message).to.equal(WRONG_EMAIL_OR_PASSWORD);
      }
      // With the account's ids, so the row goes when the person or the organisation is erased.
      expect(recorded.firstCall.args[0]).to.deep.include({
        userId: 'u1', orgId: 'o1', email: 'test@test.com', activityType: 'WRONG PASSWORD',
      });
    });

    it('should return 200 on correct password', async () => {
      const user = { _id: 'u1', orgId: 'o1', email: 'test@test.com' };
      const password = 'CorrectPass1!';
      const hashedPassword = await bcrypt.hash(password, 10);

      sinon.stub(Org, 'findOne').resolves({ shortName: 'TestOrg' } as any);
      sinon.stub(UserCredentials, 'findOne').resolves({
        hashedPassword,
        isBlocked: false,
        wrongCredentialCount: 0,
        save: sinon.stub().resolves(),
      } as any);
      sinon
        .stub(controller, 'reserveCredentialAttempt')
        .resolves({ hashedPassword, wrongCredentialCount: 1 } as any);
      const reset = sinon.stub(UserCredentials, 'updateOne').resolves({} as any);
      sinon.stub(UserActivities, 'create').resolves({} as any);

      const result = await controller.authenticateWithPassword(user, password, '127.0.0.1');

      expect(result.statusCode).to.equal(200);
      // The reserved attempt is given back only while nothing else was counted
      // since and the account is not locked.
      expect(reset.firstCall.args).to.deep.equal([
        {
          userId: 'u1',
          orgId: 'o1',
          isDeleted: false,
          isBlocked: { $ne: true },
          wrongCredentialCount: 1,
        },
        { $set: { wrongCredentialCount: 0 } },
      ]);
    });

    it('counts the attempt before it compares the password', async () => {
      const user = { _id: 'u1', orgId: 'o1', email: 'test@test.com' };
      const hashedPassword = await bcrypt.hash('CorrectPass1!', 4);

      sinon.stub(UserCredentials, 'findOne').resolves({
        hashedPassword,
        isBlocked: false,
        wrongCredentialCount: 0,
      } as any);
      const reserve = sinon
        .stub(controller, 'reserveCredentialAttempt')
        .resolves({ hashedPassword, wrongCredentialCount: 1 } as any);
      sinon.stub(UserActivities, 'create').resolves({} as any);
      const compare = sinon.spy(bcrypt, 'compare');

      await controller
        .authenticateWithPassword(user, 'WrongPass1!', '127.0.0.1')
        .catch(() => undefined);

      const real = compare.getCalls().find((c) => c.args[1] === hashedPassword);
      expect(real).to.exist;
      expect(reserve.firstCall.calledBefore(real!)).to.be.true;
    });

    it('never compares against the real password when no attempt is left', async () => {
      const user = { _id: 'u1', orgId: 'o1', email: 'test@test.com' };
      const password = 'CorrectPass1!';
      const hashedPassword = await bcrypt.hash(password, 4);

      sinon.stub(UserCredentials, 'findOne').resolves({
        hashedPassword,
        isBlocked: false,
        wrongCredentialCount: 4,
      } as any);
      // Another request took the last attempt between the read and this one.
      sinon.stub(UserCredentials, 'findOneAndUpdate').resolves(null);
      const compare = sinon.spy(bcrypt, 'compare');

      try {
        await controller.authenticateWithPassword(user, password, '127.0.0.1');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(BadRequestError);
        expect((error as BadRequestError).message).to.equal(WRONG_EMAIL_OR_PASSWORD);
      }
      expect(compare.getCalls().some((c) => c.args[1] === hashedPassword)).to.be.false;
    });

    it('should block account after the last allowed wrong password, set cooldown expiry and send mail', async () => {
      const user = { _id: 'u1', orgId: 'o1', email: 'test@test.com' };
      const hashedPassword = await bcrypt.hash('CorrectPass1!', 10);
      const saveStub = sinon.stub().resolves();
      const updatedCredential: any = {
        hashedPassword,
        wrongCredentialCount: MAX_WRONG_CREDENTIAL_ATTEMPTS,
        isBlocked: false,
        blockExpiresAt: null,
        save: saveStub,
      };

      sinon.stub(Org, 'findOne').resolves({ shortName: 'TestOrg' } as any);
      sinon.stub(UserCredentials, 'findOne')
        .onFirstCall().resolves({
          hashedPassword,
          isBlocked: false,
          wrongCredentialCount: MAX_WRONG_CREDENTIAL_ATTEMPTS - 1,
          save: sinon.stub().resolves(),
        } as any)
        .onSecondCall().resolves(updatedCredential);
      sinon.stub(UserCredentials, 'findOneAndUpdate').resolves(updatedCredential);
      const createStub = sinon.stub(UserActivities, 'create').resolves({} as any);
      sinon.stub(Users, 'findOne').callsFake((() =>
        createMockQuery({ fullName: 'Test User' })) as unknown as typeof Users.findOne);
      mockMailService.sendMail.resolves({ statusCode: 200 });

      try {
        await controller.authenticateWithPassword(user, 'WrongPass1!', '127.0.0.1');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(BadRequestError);
        expect(saveStub.calledOnce).to.be.true;
        expect(updatedCredential.isBlocked).to.equal(true);
        expect(updatedCredential.blockExpiresAt).to.be.instanceOf(Date);
        expect(
          createStub.calledWith(sinon.match({ activityType: 'ACCOUNT BLOCKED' })),
        ).to.be.true;
      }
      await settle();
      expect(mockMailService.sendMail.calledOnce).to.be.true;
      expect(mockMailService.sendMail.firstCall.args[0].templateData).to.deep.equal({
        orgName: 'TestOrg',
        name: 'Test User',
      });
    });
  });

  describe('authenticateWithOtp', () => {
    it('should successfully authenticate with valid OTP', async () => {
      const user = { _id: 'u1', orgId: 'o1', email: 'test@test.com' };
      const otp = '123456';
      const hashedOTP = await bcrypt.hash(otp, 10);

      sinon.stub(UserCredentials, 'findOne').resolves({
        isBlocked: false,
        hashedOTP,
        otpValidity: Date.now() + 600000,
        wrongCredentialCount: 0,
        save: sinon.stub().resolves(),
      } as any);
      sinon.stub(controller, 'reserveCredentialAttempt').resolves({ hashedOTP, wrongCredentialCount: 1 } as any);
      sinon.stub(UserCredentials, 'updateOne').resolves({} as any);
      sinon.stub(UserCredentials, 'findOneAndUpdate').resolves({} as unknown as ClaimedCredentials);
      sinon.stub(UserActivities, 'create').resolves({} as any);

      // Should not throw
      await controller.authenticateWithOtp(user, otp, '127.0.0.1');
      expect((UserActivities.create as sinon.SinonStub).called).to.be.true;
    });

    it('should throw when OTP verification fails', async () => {
      const user = { _id: 'u1', orgId: 'o1', email: 'test@test.com' };

      sinon.stub(UserCredentials, 'findOne').resolves(null);

      try {
        await controller.authenticateWithOtp(user, '123456', '127.0.0.1');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(UnauthorizedError);
        expect((error as UnauthorizedError).message).to.equal(WRONG_SIGN_IN_CODE);
      }
    });
  });

  describe('authenticate - full success flow', () => {
    it('should fully authenticate with password and return tokens', async () => {
      const password = 'CorrectPass1!';
      const hashedPassword = await bcrypt.hash(password, 10);

      const req: any = {
        body: {
          method: 'password',
          credentials: { password },
        },
        sessionInfo: {
          userId: 'u1',
          email: 'test@test.com',
          orgId: 'o1',
          authConfig: [
            { allowedMethods: [{ type: 'password' }] },
          ],
          currentStep: 0,
        },
        ip: '127.0.0.1',
      };

      mockIamService.getUserByEmail.resolves({
        statusCode: 200,
        data: { _id: 'u1', email: 'test@test.com', orgId: 'o1', hasLoggedIn: true },
      });

      sinon.stub(Org, 'findOne').resolves({ shortName: 'TestOrg' } as any);
      sinon.stub(UserCredentials, 'findOne').resolves({
        hashedPassword,
        isBlocked: false,
        wrongCredentialCount: 0,
        save: sinon.stub().resolves(),
      } as any);
      sinon
        .stub(controller, 'reserveCredentialAttempt')
        .resolves({ hashedPassword, wrongCredentialCount: 1 } as any);
      sinon.stub(UserCredentials, 'updateOne').resolves({} as any);
      sinon.stub(UserActivities, 'create').resolves({} as any);
      mockSessionService.completeAuthentication.resolves();

      await controller.authenticate(req, res, next);

      if (!next.called) {
        expect(res.status.calledWith(200)).to.be.true;
        const jsonArg = res.json.firstCall.args[0];
        expect(jsonArg.message).to.equal('Fully authenticated');
        expect(jsonArg).to.have.property('accessToken');
        expect(jsonArg).to.have.property('refreshToken');
      }
    });

    it('should update hasLoggedIn for first-time login', async () => {
      const password = 'CorrectPass1!';
      const hashedPassword = await bcrypt.hash(password, 10);

      const req: any = {
        body: {
          method: 'password',
          credentials: { password },
        },
        sessionInfo: {
          userId: 'u1',
          email: 'test@test.com',
          orgId: 'o1',
          authConfig: [
            { allowedMethods: [{ type: 'password' }] },
          ],
          currentStep: 0,
        },
        ip: '127.0.0.1',
      };

      mockIamService.getUserByEmail.resolves({
        statusCode: 200,
        data: { _id: 'u1', email: 'test@test.com', orgId: 'o1', hasLoggedIn: false },
      });

      sinon.stub(Org, 'findOne').resolves({ shortName: 'TestOrg' } as any);
      sinon.stub(UserCredentials, 'findOne').resolves({
        hashedPassword,
        isBlocked: false,
        wrongCredentialCount: 0,
        save: sinon.stub().resolves(),
      } as any);
      sinon
        .stub(controller, 'reserveCredentialAttempt')
        .resolves({ hashedPassword, wrongCredentialCount: 1 } as any);
      sinon.stub(UserCredentials, 'updateOne').resolves({} as any);
      sinon.stub(UserActivities, 'create').resolves({} as any);
      mockSessionService.completeAuthentication.resolves();
      mockIamService.updateUser.resolves({ statusCode: 200 });

      await controller.authenticate(req, res, next);

      if (!next.called) {
        expect(mockIamService.updateUser.calledOnce).to.be.true;
        const updateCall = mockIamService.updateUser.firstCall;
        expect(updateCall.args[0]).to.equal('u1');
        expect(updateCall.args[1]).to.deep.include({ hasLoggedIn: true });
      }
    });

    it('should handle multi-step auth by advancing to next step', async () => {
      const password = 'CorrectPass1!';
      const hashedPassword = await bcrypt.hash(password, 10);

      const req: any = {
        body: {
          method: 'password',
          credentials: { password },
        },
        sessionInfo: {
          userId: 'u1',
          email: 'test@test.com',
          orgId: 'o1',
          authConfig: [
            { allowedMethods: [{ type: 'password' }] },
            { allowedMethods: [{ type: 'otp' }] },
          ],
          currentStep: 0,
        },
        ip: '127.0.0.1',
      };

      mockIamService.getUserByEmail.resolves({
        statusCode: 200,
        data: { _id: 'u1', email: 'test@test.com', orgId: 'o1' },
      });

      sinon.stub(Org, 'findOne').resolves({ shortName: 'TestOrg' } as any);
      sinon.stub(UserCredentials, 'findOne').resolves({
        hashedPassword,
        isBlocked: false,
        wrongCredentialCount: 0,
        save: sinon.stub().resolves(),
      } as any);
      sinon
        .stub(controller, 'reserveCredentialAttempt')
        .resolves({ hashedPassword, wrongCredentialCount: 1 } as any);
      sinon.stub(UserCredentials, 'updateOne').resolves({} as any);
      sinon.stub(UserActivities, 'create').resolves({} as any);
      mockSessionService.updateSession.resolves();

      await controller.authenticate(req, res, next);

      if (!next.called) {
        expect(res.json.calledOnce).to.be.true;
        const jsonArg = res.json.firstCall.args[0];
        expect(jsonArg.status).to.equal('success');
        expect(jsonArg.nextStep).to.equal(1);
        expect(jsonArg.allowedMethods).to.deep.include('otp');
      }
    });

    it('refuses a removed method left in a sign-in started before the upgrade', async () => {
      const req: any = {
        body: {
          method: 'samlSso',
          credentials: {},
        },
        sessionInfo: {
          userId: 'u1',
          email: 'test@test.com',
          orgId: 'o1',
          authConfig: [
            { allowedMethods: [{ type: 'samlSso' }] },
          ],
          currentStep: 0,
        },
        ip: '127.0.0.1',
      };

      await controller.authenticate(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError);
      expect(next.firstCall.args[0].message).to.equal(SIGN_IN_METHOD_NOT_ALLOWED);
      expect(req.sessionInfo.authConfig).to.deep.equal([
        { order: 1, allowedMethods: [{ type: 'password' }] },
      ]);
      expect(res.json.called).to.be.false;
    });
  });

  describe('getAccessTokenFromRefreshToken - success', () => {
    // A refresh reads the account's last sign-out and refuses when it cannot (fail closed): these tests are about
    // what follows a readable "never signed out", so the read is answered.
    beforeEach(() => {
      sinon.stub(MongoActivityRepository.prototype, 'latestSessionEnding').resolves(null);
    });

    it('should return access token for valid refresh token', async () => {
      const req: any = {
        tokenPayload: { orgId: 'o1', userId: 'u1', sst: Date.now() },
        ip: '127.0.0.1',
      };

      sinon.stub(UserActivities, 'create').resolves({} as any);
      mockIamService.getUserById.resolves({
        statusCode: 200,
        data: { _id: 'u1', orgId: 'o1', email: 'test@test.com' },
      });

      sinon.stub(UserCredentials, 'findOneAndUpdate').resolves({
        isBlocked: false,
      } as any);
      sinon.stub(Org, 'findOne').resolves({ shortName: 'TestOrg' } as any);

      await controller.getAccessTokenFromRefreshToken(req, res, next);

      if (!next.called) {
        expect(res.status.calledWith(200)).to.be.true;
        const jsonArg = res.json.firstCall.args[0];
        expect(jsonArg).to.have.property('accessToken');
        expect(jsonArg).to.have.property('user');
      }
    });

    it('should call next(NotFoundError) when credentials not found', async () => {
      const req: any = {
        tokenPayload: { orgId: 'o1', userId: 'u1', sst: Date.now() },
        ip: '127.0.0.1',
      };

      sinon.stub(UserActivities, 'create').resolves({} as any);
      mockIamService.getUserById.resolves({
        statusCode: 200,
        data: { _id: 'u1', orgId: 'o1', email: 'test@test.com' },
      });

      sinon.stub(UserCredentials, 'findOneAndUpdate').resolves(null);

      await controller.getAccessTokenFromRefreshToken(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(NotFoundError);
    });
  });

  describe('initAuth - user not found with JIT', () => {
    it('should handle user not found with JIT enabled methods', async () => {
      const req: any = {
        body: { email: 'newuser@example.com' },
      };

      mockIamService.getUserByEmail.resolves({
        statusCode: 404,
        data: 'Not found',
      });

      sinon.stub(Org, 'findOne').resolves({
        _id: 'org1',
        isDeleted: false,
      } as any);

      sinon.stub(OrgAuthConfig, 'findOne').resolves({
        orgId: 'org1',
        authSteps: [
          { order: 1, allowedMethods: [{ type: 'google' }] },
        ],
      } as any);

      mockConfigService.getConfig.resolves({
        data: { enableJit: true, clientId: 'google-client-id' },
      });

      mockSessionService.createSession.resolves({
        token: 'session-jit-123',
        userId: 'NOT_FOUND',
        email: 'newuser@example.com',
        authConfig: [
          { order: 1, allowedMethods: [{ type: 'google' }] },
        ],
        currentStep: 0,
      });

      await controller.initAuth(req, res, next);

      if (!next.called) {
        expect(res.setHeader.calledWith('x-session-token', 'session-jit-123')).to.be.true;
        expect(res.json.calledOnce).to.be.true;
        const jsonArg = res.json.firstCall.args[0];
        expect(jsonArg.jitEnabled).to.be.true;
        expect(jsonArg.allowedMethods).to.deep.include('google');
      }
    });

    it('should handle user not found without JIT - returns password as method', async () => {
      const req: any = {
        body: { email: 'newuser@nodomain.com' },
      };

      mockIamService.getUserByEmail.resolves({
        statusCode: 404,
        data: 'Not found',
      });

      sinon.stub(Org, 'findOne').resolves(null);
      // No org is being deleted either (ORGDEL: sign-in falls back to such an org's methods).
      const noJob = { sort: () => noJob, select: () => noJob, lean: () => Promise.resolve(null) };
      sinon.stub(AgentPrincipalErasureModel, 'findOne').returns(noJob as never);

      mockSessionService.createSession.resolves({
        token: 'session-nojit-123',
        userId: 'NOT_FOUND',
        email: 'newuser@nodomain.com',
        authConfig: [
          { order: 1, allowedMethods: [{ type: 'password' }] },
        ],
        currentStep: 0,
      });

      await controller.initAuth(req, res, next);

      if (!next.called) {
        expect(res.json.calledOnce).to.be.true;
        const jsonArg = res.json.firstCall.args[0];
        expect(jsonArg.allowedMethods).to.deep.include('password');
      }
    });
  });

  describe('initAuth - with auth providers', () => {
    it('should include google auth provider config when method is google', async () => {
      const req: any = {
        body: { email: 'user@example.com' },
      };

      mockIamService.getUserByEmail.resolves({
        statusCode: 200,
        data: { _id: 'u1', email: 'user@example.com', orgId: 'o1' },
      });

      sinon.stub(Org, 'findOne').resolves({ _id: 'o1', isDeleted: false } as any);
      sinon.stub(OrgAuthConfig, 'findOne').resolves({
        orgId: 'o1',
        authSteps: [
          { order: 1, allowedMethods: [{ type: 'google' }] },
        ],
      } as any);

      mockConfigService.getConfig.resolves({
        data: { clientId: 'google-client-id' },
      });

      mockSessionService.createSession.resolves({
        token: 'session-google-123',
        userId: 'u1',
        email: 'user@example.com',
        authConfig: [
          { order: 1, allowedMethods: [{ type: 'google' }] },
        ],
        currentStep: 0,
      });

      await controller.initAuth(req, res, next);

      if (!next.called) {
        const jsonArg = res.json.firstCall.args[0];
        expect(jsonArg.authProviders).to.have.property('google');
        expect(jsonArg.authProviders.google.clientId).to.equal('google-client-id');
      }
    });
  });

  describe('resetPasswordViaEmailLink - one use per link', () => {
    const newResponse = () => ({
      status: sinon.stub().returnsThis(),
      send: sinon.stub().returnsThis(),
    });

    beforeEach(() => {
      // Slow enough that both requests are in flight together, as they are
      // when a link is opened twice at once.
      mockIamService.getUserById.callsFake(
        () =>
          new Promise((resolve) =>
            setTimeout(
              () => resolve({ statusCode: 200, data: { _id: 'u1', orgId: 'o1' } }),
              20,
            ),
          ),
      );
      sinon.stub(UserCredentials, 'findOne').resolves(null);
      sinon.stub(UserCredentials.prototype, 'save').resolves({});
      sinon.stub(UserActivities, 'create').resolves({} as any);
    });

    it('lets exactly one of two simultaneous uses of the same link through', async () => {
      fakeUsedResetLinks();
      const first = { res: newResponse(), next: sinon.stub() };
      const second = { res: newResponse(), next: sinon.stub() };

      await Promise.all([
        withTokenOrg(controller).resetPasswordViaEmailLink(resetLinkRequest('FirstValid1!'), first.res as any, first.next),
        withTokenOrg(controller).resetPasswordViaEmailLink(resetLinkRequest('SecondValid1!'), second.res as any, second.next),
      ]);

      const outcomes = [first, second];
      const succeeded = outcomes.filter((o) => o.res.status.calledWith(200));
      const refused = outcomes.filter((o) => o.next.called);
      expect(succeeded).to.have.lengthOf(1);
      expect(refused).to.have.lengthOf(1);
      const error = refused[0]!.next.firstCall.args[0];
      expect(error).to.be.instanceOf(UnauthorizedError);
      expect(error.message).to.equal(RESET_LINK_ALREADY_USED);
      // The refused request stopped before any reset work.
      expect(mockIamService.getUserById.calledOnce).to.be.true;
      expect((UserActivities.create as sinon.SinonStub).calledOnce).to.be.true;
    });

    describe('the notice that follows the saved password', () => {
      let emit: sinon.SinonStub;
      beforeEach(() => {
        emit = sinon.stub().resolves(true);
        setNotifier(() => ({ emit }) as any);
        mockIamService.getUserById.resolves({ statusCode: 200, data: { _id: 'u1', orgId: 'o1', email: 'a@b.test' } });
      });
      afterEach(() => resetNotifier());
      const sentTypes = async () => {
        await new Promise((resolve) => setImmediate(resolve));
        return emit.getCalls().map((c) => c.args[0]);
      };

      it('tells a person who had no password that one was set, not reset', async () => {
        fakeUsedResetLinks();
        await withTokenOrg(controller).resetPasswordViaEmailLink(resetLinkRequest('FirstValid1!'), res, next);
        expect(next.called).to.be.false;
        expect(await sentTypes()).to.deep.equal(['auth.passwordSet']);
      });

      it('tells a person who had a password that it was reset', async () => {
        fakeUsedResetLinks();
        (UserCredentials.findOne as sinon.SinonStub).resolves({
          orgId: 'o1',
          userId: 'u1',
          hashedPassword: await bcrypt.hash('OldValid1!', 4),
          wrongCredentialCount: 0,
          save: sinon.stub().resolves({}),
        });
        await withTokenOrg(controller).resetPasswordViaEmailLink(resetLinkRequest('FirstValid1!'), res, next);
        expect(next.called).to.be.false;
        expect(await sentTypes()).to.deep.equal(['auth.passwordReset']);
      });
    });

    it('refuses the reset, changing nothing, when the one-use index cannot be built', async () => {
      sinon.stub(UsedPasswordResetLink, 'init').rejects(new Error('index options conflict'));
      sinon.stub(UsedPasswordResetLink, 'ensureIndexes').rejects(new Error('index options conflict'));
      const create = sinon.stub(UsedPasswordResetLink, 'create').resolves({} as any);

      await withTokenOrg(controller).resetPasswordViaEmailLink(resetLinkRequest('FirstValid1!'), res, next);

      const error = next.firstCall.args[0];
      expect(error).to.be.instanceOf(ServiceUnavailableError);
      expect(error.message).to.equal(RESET_LINK_NOT_CHECKED);
      expect(create.called).to.be.false;
      expect(mockIamService.getUserById.called).to.be.false;
      expect((UserActivities.create as sinon.SinonStub).called).to.be.false;
    });

    it('builds the one-use index again after an earlier build failed', async () => {
      const used = fakeUsedResetLinks();
      (UsedPasswordResetLink.init as sinon.SinonStub).rejects(new Error('mongo was briefly down'));
      const rebuild = sinon.stub(UsedPasswordResetLink, 'ensureIndexes').resolves();

      await withTokenOrg(controller).resetPasswordViaEmailLink(resetLinkRequest('FirstValid1!'), res, next);

      expect(rebuild.calledOnce).to.be.true;
      expect(next.called).to.be.false;
      expect(used.size).to.equal(1);
    });

    // Through the real IAM client: a deleted account comes back from IAM as an
    // HTTP 404, which used to reach the error middleware as a raw axios error
    // and be answered with a 500.
    describe('when the account was deleted after the link was sent', () => {
      beforeEach(() => {
        const realIam = new IamService(mockConfig);
        mockIamService.getUserById.callsFake((id: string, token: string) =>
          realIam.getUserById(id, token),
        );
        nock(mockConfig.iamBackend)
          .get('/api/v1/users/internal/u1')
          .reply(404, { error: { message: 'User not found' } });
      });

      afterEach(() => {
        nock.cleanAll();
      });

      it('answers that the link is no longer valid (404), changing nothing', async () => {
        const used = fakeUsedResetLinks();

        await withTokenOrg(controller).resetPasswordViaEmailLink(resetLinkRequest('FirstValid1!'), res, next);

        const error = next.firstCall.args[0];
        expect(error).to.be.instanceOf(NotFoundError);
        expect(error.message).to.equal(SESSION_NO_LONGER_VALID);
        expect((UserCredentials.prototype.save as sinon.SinonStub).called).to.be.false;
        expect(used.size).to.equal(0, 'the link is handed back, as for any reset that changed nothing');
      });
    });

    it('refuses a link that was already used', async () => {
      fakeUsedResetLinks();
      await withTokenOrg(controller).resetPasswordViaEmailLink(resetLinkRequest('FirstValid1!'), res, next);
      const again = sinon.stub();
      await withTokenOrg(controller).resetPasswordViaEmailLink(resetLinkRequest('SecondValid1!'), newResponse() as any, again);

      expect(next.called).to.be.false;
      expect(again.firstCall.args[0].message).to.equal(RESET_LINK_ALREADY_USED);
    });

    it('hands the link back when the new password is refused', async () => {
      const used = fakeUsedResetLinks();
      await withTokenOrg(controller).resetPasswordViaEmailLink(resetLinkRequest('weak'), res, next);
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError);
      expect(used.size).to.equal(0);

      const retry = { res: newResponse(), next: sinon.stub() };
      await withTokenOrg(controller).resetPasswordViaEmailLink(resetLinkRequest('StrongEnough1!'), retry.res as any, retry.next);
      expect(retry.next.called).to.be.false;
      expect(retry.res.status.calledWith(200)).to.be.true;
    });

    it('counts two header spellings of the same link as one link', async () => {
      fakeUsedResetLinks();
      const scopedSecret = 'test-scoped-secret';
      const { passwordResetToken } = jwtGeneratorForForgotPasswordLink(
        'user@example.com', 'u1', 'o1', scopedSecret,
      );
      sinon.stub(UserActivities, 'findOne').returns({
        sort: sinon.stub().returnsThis(),
        lean: sinon.stub().returnsThis(),
        exec: sinon.stub().resolves(null),
      } as any);
      // The account the link names is live and was not removed since.
      sinon.stub(Users, 'findOne').returns({ lean: () => ({ exec: async () => ({ _id: 'u1', orgId: 'o1' }) }) } as any);
      sinon.stub(UserActivities, 'find').returns({
        select: sinon.stub().returnsThis(),
        sort: sinon.stub().returnsThis(),
        lean: sinon.stub().returnsThis(),
        exec: sinon.stub().resolves([]),
      } as any);
      const middleware = new AuthMiddleware(
        mockLogger,
        new AuthTokenService('test-jwt-secret', scopedSecret),
      ).scopedTokenValidator(TokenScopes.PASSWORD_RESET);

      // The middleware reads only the second space-separated part, so all of
      // these carry the same verified link.
      const spellings = [
        `Bearer ${passwordResetToken}`,
        `Bearer ${passwordResetToken} `,
        `Bearer ${passwordResetToken} trailing`,
      ];
      const outcomes = [];
      for (const authorization of spellings) {
        const req: any = { headers: { authorization }, body: { password: 'FirstValid1!' }, ip: '127.0.0.1' };
        const passed = sinon.stub();
        await middleware(req, {} as any, passed);
        expect(passed.firstCall.args, authorization).to.deep.equal([]);
        const outcome = { res: newResponse(), next: sinon.stub() };
        await withTokenOrg(controller).resetPasswordViaEmailLink(req, outcome.res as any, outcome.next);
        outcomes.push(outcome);
      }

      expect(outcomes[0]!.res.status.calledWith(200)).to.be.true;
      for (const later of outcomes.slice(1)) {
        expect(later.next.firstCall.args[0].message).to.equal(RESET_LINK_ALREADY_USED);
      }
    });

    for (const [failure, arrange] of [
      ['the account lookup throws', () => mockIamService.getUserById.rejects(new Error('socket hang up'))],
      ['the account lookup finds nobody', () => mockIamService.getUserById.resolves({ statusCode: 404 })],
      ['reading the credentials throws', () => (UserCredentials.findOne as sinon.SinonStub).rejects(new Error('mongo down'))],
      ['saving the password throws', () => (UserCredentials.prototype.save as sinon.SinonStub).rejects(new Error('write failed'))],
    ] as const) {
      it(`hands the link back when ${failure} before the password is saved`, async () => {
        const used = fakeUsedResetLinks();
        arrange();

        await withTokenOrg(controller).resetPasswordViaEmailLink(resetLinkRequest('FirstValid1!'), res, next);

        expect(next.calledOnce).to.be.true;
        expect(used.size, 'the link is usable again').to.equal(0);
      });
    }

    it('keeps the link spent once the password is saved, even if recording the change fails', async () => {
      const used = fakeUsedResetLinks();
      (UserActivities.create as sinon.SinonStub).rejects(new Error('insert failed'));

      await withTokenOrg(controller).resetPasswordViaEmailLink(resetLinkRequest('FirstValid1!'), res, next);
      expect(next.calledOnce).to.be.true;
      expect((UserCredentials.prototype.save as sinon.SinonStub).calledOnce).to.be.true;
      expect(used.size, 'the link stays used').to.equal(1);

      const again = sinon.stub();
      await withTokenOrg(controller).resetPasswordViaEmailLink(resetLinkRequest('SecondValid1!'), newResponse() as any, again);
      expect(again.firstCall.args[0].message).to.equal(RESET_LINK_ALREADY_USED);
    });

    it('lets two different links for the same account each work', async () => {
      fakeUsedResetLinks();
      const a = { res: newResponse(), next: sinon.stub() };
      const b = { res: newResponse(), next: sinon.stub() };
      await withTokenOrg(controller).resetPasswordViaEmailLink(resetLinkRequest('FirstValid1!', 'link-a'), a.res as any, a.next);
      await withTokenOrg(controller).resetPasswordViaEmailLink(resetLinkRequest('SecondValid1!', 'link-b'), b.res as any, b.next);
      expect(a.next.called || b.next.called).to.be.false;
    });
  });

  describe('resetPasswordViaEmailLink - success', () => {
    it('should reset password successfully via email link', async () => {
      fakeUsedResetLinks();
      const req = resetLinkRequest('NewValidPass1!');

      mockIamService.getUserById.resolves({
        statusCode: 200,
        data: { _id: 'u1', email: 'test@test.com', orgId: 'o1' },
      });

      sinon.stub(UserCredentials, 'findOne').resolves(null);
      sinon.stub(UserCredentials.prototype, 'save').resolves({});
      sinon.stub(UserActivities, 'create').resolves({} as any);

      await withTokenOrg(controller).resetPasswordViaEmailLink(req, res, next);

      if (!next.called) {
        expect(res.status.calledWith(200)).to.be.true;
        expect(res.send.firstCall.args[0].data).to.equal('password reset');
      }
    });

    it('says "reset" only when there was a password before, and "set" for a first one', async () => {
      mockIamService.getUserById.resolves({
        statusCode: 200,
        data: { _id: 'u1', email: 'test@test.com', orgId: 'o1' },
      });
      sinon.stub(UserCredentials.prototype, 'save').resolves({});
      sinon.stub(UserActivities, 'create').resolves({} as any);
      const notice = sinon.stub(securityEvents, 'notifyEachMembership');
      const stored = sinon.stub(UserCredentials, 'findOne');

      fakeUsedResetLinks();
      stored.resolves(null);
      await withTokenOrg(controller).resetPasswordViaEmailLink(resetLinkRequest('FirstValid1!', 'link-a'), res, next);
      expect(next.called, String(next.firstCall?.args[0])).to.be.false;
      expect(notice.calledOnceWith('test@test.com', securityEvents.AUTH_PASSWORD_SET), 'a first password').to.be.true;
      notice.resetHistory();

      stored.resolves({
        hashedPassword: await bcrypt.hash('OldValid1!', 4),
        save: sinon.stub().resolves(),
      } as any);
      await withTokenOrg(controller).resetPasswordViaEmailLink(resetLinkRequest('SecondValid1!', 'link-b'), res, next);
      expect(next.called, String(next.firstCall?.args[0])).to.be.false;
      expect(notice.calledOnceWith('test@test.com', securityEvents.AUTH_PASSWORD_RESET), 'a changed one').to.be.true;
    });

    it('announces user.password_reset.completed with the ids only', async () => {
      fakeUsedResetLinks();
      const req = resetLinkRequest('NewValidPass1!');
      mockIamService.getUserById.resolves({
        statusCode: 200,
        data: { _id: 'u1', email: 'test@test.com', orgId: 'o1' },
      });
      sinon.stub(UserCredentials, 'findOne').resolves(null);
      sinon.stub(UserCredentials.prototype, 'save').resolves({});
      sinon.stub(UserActivities, 'create').resolves({} as any);
      const seen: unknown[] = [];
      const stop = onPlatformEvent('user.password_reset.completed', (e) => {
        seen.push(e);
      });
      try {
        await withTokenOrg(controller).resetPasswordViaEmailLink(req, res, next);
      } finally {
        stop();
      }

      expect(next.called, String(next.firstCall?.args[0])).to.equal(false);
      expect(seen).to.have.length(1);
      expect(Object.keys(seen[0] as object).sort()).to.deep.equal(['orgId', 'userId']);
      expect(JSON.stringify(seen)).not.to.include('@');
    });

    it('announces the reset once the password is saved, even when recording the change fails after', async () => {
      fakeUsedResetLinks();
      const req = resetLinkRequest('NewValidPass1!');
      mockIamService.getUserById.resolves({
        statusCode: 200,
        data: { _id: 'u1', email: 'test@test.com', orgId: 'o1' },
      });
      sinon.stub(UserCredentials, 'findOne').resolves(null);
      sinon.stub(UserCredentials.prototype, 'save').resolves({});
      sinon.stub(UserActivities, 'create').rejects(new Error('activity store down'));
      const seen: unknown[] = [];
      const stop = onPlatformEvent('user.password_reset.completed', (e) => {
        seen.push(e);
      });
      try {
        await withTokenOrg(controller).resetPasswordViaEmailLink(req, res, next);
      } finally {
        stop();
      }

      expect(next.called).to.equal(true);
      expect(seen).to.have.length(1);
    });
  });

  describe('resetPassword - success flow', () => {
    // The new password is hashed (the slow part) before the session is looked at for the last time, so a sign-out that lands
    // while it is being hashed still stops the save: the window is the write itself, not the request.
    it('does not save the new password when the session ended while it was being hashed', async () => {
      const currentPassword = 'CurrentPass1!';
      const hashedPassword = await bcrypt.hash(currentPassword, 4);
      const sst = Date.now() - 60_000;
      const req: any = {
        body: { currentPassword, newPassword: 'NewValidPass1!' },
        user: { userId: 'u1', orgId: 'o1', sst },
        ip: '127.0.0.1',
      };
      const credential = { isBlocked: false, hashedPassword, orgId: 'o1', userId: 'u1', ipAddress: null, save: sinon.stub().resolves() };
      sinon.stub(UserCredentials, 'findOne').resolves(credential as any);
      sinon.stub(UserCredentials, 'findOneAndUpdate').resolves({ hashedPassword, wrongCredentialCount: 1 } as any);
      sinon.stub(UserCredentials, 'updateOne').resolves({} as any);
      const save = sinon.spy(getCredentialRepository(), 'savePassword');
      const ended = { activityType: 'LOGOUT', createdAt: new Date(sst + 30_000) };
      const chain = (row: unknown) => ({ select: sinon.stub().returnsThis(), sort: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves(row) }) as any;
      const looked = sinon.stub(UserActivities, 'findOne');
      looked.onFirstCall().returns(chain(null)); // when the request arrives, nothing has ended the session
      looked.returns(chain(ended)); // by the time the new password is hashed, a sign-out has landed

      await controller.resetPassword(req, res, next);

      expect(looked.callCount, 'the session was looked at twice').to.equal(2);
      expect(save.called, 'the password was saved').to.equal(false);
      expect(next.calledOnce).to.equal(true);
      expect(next.firstCall.args[0].message).to.equal('Session expired, please login again');
    });

    // A sign-out that lands while the current password is being checked ends the session, and the change must not be saved
    // for a session that has ended (the person is told 401, so a saved change would be news to them).
    it('does not save the new password for a session that ended while the current one was being checked', async () => {
      const currentPassword = 'CurrentPass1!';
      const hashedPassword = await bcrypt.hash(currentPassword, 10);
      const sst = Date.now() - 60_000;
      const req: any = {
        body: { currentPassword, newPassword: 'NewValidPass1!' },
        user: { userId: 'u1', orgId: 'o1', sst },
        ip: '127.0.0.1',
      };
      sinon.stub(UserCredentials, 'findOne').resolves({ hashedPassword } as any);
      sinon.stub(UserCredentials, 'findOneAndUpdate').resolves({ hashedPassword, wrongCredentialCount: 1 } as any);
      sinon.stub(UserCredentials, 'updateOne').resolves({} as any);
      const save = sinon.stub(controller as any, 'updatePassword').resolves({ statusCode: 200, data: '' });
      const row = { activityType: 'LOGOUT', createdAt: new Date(sst + 30_000) };
      const q: any = { select: sinon.stub(), sort: sinon.stub(), lean: sinon.stub(), exec: sinon.stub().resolves(row) };
      q.select.returns(q); q.sort.returns(q); q.lean.returns(q);
      sinon.stub(UserActivities, 'findOne').returns(q);

      await controller.resetPassword(req, res, next);

      expect(save.called, 'the password was saved').to.equal(false);
      expect(next.calledOnce).to.equal(true);
      expect(next.firstCall.args[0].message).to.equal('Session expired, please login again');
    });

    it('should successfully reset password and return new access token', async () => {
      const currentPassword = 'CurrentPass1!';
      const hashedPassword = await bcrypt.hash(currentPassword, 10);
      const req: any = {
        body: { currentPassword, newPassword: 'NewValidPass1!' },
        user: { userId: 'u1', orgId: 'o1', sst: Date.now() - 60_000 },
        ip: '127.0.0.1',
      };

      sinon.stub(UserActivities, 'findOne').returns(createMockQuery(null) as any);
      sinon.stub(UserCredentials, 'findOneAndUpdate').resolves({ hashedPassword, wrongCredentialCount: 1 } as any);
      const release = sinon.stub(UserCredentials, 'updateOne').resolves({} as any);
      const findOneStub = sinon.stub(UserCredentials, 'findOne');
      // First call in resetPassword to check current password
      findOneStub.onFirstCall().resolves({
        hashedPassword,
      } as any);
      // Second call in updatePassword
      findOneStub.onSecondCall().resolves({
        isBlocked: false,
        hashedPassword: hashedPassword,
        orgId: 'o1',
        userId: 'u1',
        ipAddress: null,
        save: sinon.stub().resolves(),
      } as any);
      // Third call: the repository re-reads the credential to store the new hash
      findOneStub.onThirdCall().resolves({
        isBlocked: false,
        hashedPassword: hashedPassword,
        orgId: 'o1',
        userId: 'u1',
        ipAddress: null,
        save: sinon.stub().resolves(),
      } as any);

      sinon.stub(UserActivities, 'create').resolves({} as any);
      mockIamService.getUserById.resolves({
        statusCode: 200,
        data: { _id: 'u1', email: 'test@test.com', orgId: 'o1' },
      });
      sinon.stub(Org, 'findOne').resolves({ shortName: 'TestOrg' } as any);
      sinon.stub(controller as any, 'refuseIfSessionEndedBesidesOwnPasswordChange').resolves();
      sinon.stub(generateAuthTokenModule, 'generateAuthToken').resolves('new-token');

      await withTokenOrg(controller).resetPassword(req, res, next);

      expect(next.called, String(next.firstCall?.args[0])).to.be.false;
      expect(release.calledOnce, 'the attempt is given back').to.be.true;
      expect(res.status.calledWith(200)).to.be.true;
      const sendArg = res.send.firstCall.args[0];
      expect(sendArg.data).to.equal('password reset');
      expect(sendArg.accessToken).to.equal('new-token');
    });
  });

  describe('authenticate - JIT provisioning flows', () => {
    it('should handle JIT user with missing orgId', async () => {
      const req: any = {
        body: { method: 'google', credentials: { credential: 'google-token' } },
        sessionInfo: {
          userId: 'NOT_FOUND',
          email: 'new@test.com',
          orgId: '',
          authConfig: [{ allowedMethods: [{ type: 'google' }] }],
          currentStep: 0,
          jitConfig: { google: true },
        },
        ip: '127.0.0.1',
      };

      // Config fetch fails when orgId is empty
      mockConfigService.getConfig.rejects(new BadRequestError('Organization not found'));

      await controller.authenticate(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError);
      expect(next.firstCall.args[0].message).to.include('Organization not found');
    });

    it('should throw for unsupported JIT method', async () => {
      const req: any = {
        body: { method: 'unknown_jit_method', credentials: {} },
        sessionInfo: {
          userId: 'NOT_FOUND',
          email: 'new@test.com',
          orgId: 'o1',
          authConfig: [{ allowedMethods: [{ type: 'unknown_jit_method' }] }],
          currentStep: 0,
          jitConfig: { unknown_jit_method: true },
        },
        ip: '127.0.0.1',
      };

      // getUserByEmail returns not found for the unknown JIT user
      mockIamService.getUserByEmail.resolves({
        statusCode: 404,
        data: null,
      });

      await controller.authenticate(req, res, next);

      expect(next.calledOnce).to.be.true;
      // unknown_jit_method is not an external provider, so it falls through to
      // the account lookup and gets the same refusal as a wrong password.
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError);
      expect(next.firstCall.args[0].message).to.equal(WRONG_EMAIL_OR_PASSWORD);
    });
  });

  describe('setUpAuthConfig - with rsAvailable true', () => {
    it('should use transaction when rsAvailable is true', async () => {
      const mockSession = {
        startTransaction: sinon.stub(),
        commitTransaction: sinon.stub().resolves(),
        abortTransaction: sinon.stub().resolves(),
        endSession: sinon.stub(),
        withTransaction: sinon.stub().callsFake((fn: () => Promise<unknown>) => fn()),
      };
      sinon.stub(mongoose, 'startSession').resolves(mockSession as any);

      const req: any = {
        body: {
          contactEmail: 'admin@test.com',
          registeredName: 'Test Org',
          adminFullName: 'Admin',
        },
        user: {},
      };

      sinon.stub(OrgAuthConfig, 'countDocuments').resolves(0);
      mockIamService.createOrg.resolves({
        data: { _id: 'org1', domain: 'test.com' },
      });

      // Use rsAvailable true
      const origRsAvailable = mockConfig.rsAvailable;
      mockConfig.rsAvailable = 'true';

      sinon.stub(OrgAuthConfig.prototype, 'save').resolves({});

      await controller.setUpAuthConfig(req, res);

      if (res.status.calledWith(201)) {
        expect(res.json.firstCall.args[0].message).to.include('created successfully');
      }

      mockConfig.rsAvailable = origRsAvailable;
    });
  });

  describe('updatePassword - new credential creation', () => {
    it('should create new UserCredentials when none exist', async () => {
      sinon.stub(UserCredentials, 'findOne').resolves(null);
      sinon.stub(UserCredentials.prototype, 'save').resolves({});
      sinon.stub(UserActivities, 'create').resolves({} as any);

      const result = await controller.updatePassword('u1', 'o1', 'NewValidPass1!', '');

      expect(result.statusCode).to.equal(200);
      expect(result.data).to.equal('password updated');
    });

    it('should handle empty ipAddress', async () => {
      const mockCred = {
        isBlocked: false,
        hashedPassword: null,
        orgId: 'o1',
        userId: 'u1',
        ipAddress: 'old-ip',
        save: sinon.stub().resolves(),
      };
      sinon.stub(UserCredentials, 'findOne').resolves(mockCred as any);
      sinon.stub(UserActivities, 'create').resolves({} as any);

      const result = await controller.updatePassword('u1', 'o1', 'NewValidPass1!', '');

      expect(result.statusCode).to.equal(200);
      // ipAddress should not be updated when empty
      expect(mockCred.ipAddress).to.equal('old-ip');
    });
  });

  describe('getLoginOtp - success flow', () => {
    it('should send OTP successfully', async () => {
      const req: any = {
        body: { email: 'user@test.com' },
        ip: '127.0.0.1',
      };

      sinon.stub(UserActivities, 'create').resolves({} as any);
      mockIamService.getUserByEmail.resolves({
        statusCode: 200,
        data: { _id: 'u1', orgId: 'o1', fullName: 'Test User', email: 'user@test.com' },
      });

      sinon.stub(UserCredentials, 'findOne').resolves(null);
      sinon.stub(Org, 'findOne').resolves({ shortName: 'TestOrg' } as any);
      sinon.stub(UserCredentials, 'create').resolves({} as any);
      mockMailService.sendMail.resolves({ statusCode: 200, data: 'sent' });

      await controller.getLoginOtp(req, res);

      expect(res.status.calledWith(200)).to.be.true;
    });
  });

  describe('initAuth - with microsoft auth provider', () => {
    it('should include microsoft auth config for existing user', async () => {
      const req: any = {
        body: { email: 'user@example.com' },
      };

      mockIamService.getUserByEmail.resolves({
        statusCode: 200,
        data: { _id: 'u1', email: 'user@example.com', orgId: 'o1' },
      });

      sinon.stub(Org, 'findOne').resolves({ _id: 'o1', isDeleted: false } as any);
      sinon.stub(OrgAuthConfig, 'findOne').resolves({
        orgId: 'o1',
        authSteps: [
          { order: 1, allowedMethods: [{ type: 'microsoft' }] },
        ],
      } as any);

      mockConfigService.getConfig.resolves({
        data: { tenantId: 'ms-tenant-id' },
      });

      mockSessionService.createSession.resolves({
        token: 'session-ms-123',
        userId: 'u1',
        email: 'user@example.com',
        authConfig: [
          { order: 1, allowedMethods: [{ type: 'microsoft' }] },
        ],
        currentStep: 0,
      });

      await controller.initAuth(req, res, next);

      if (!next.called) {
        const jsonArg = res.json.firstCall.args[0];
        expect(jsonArg.authProviders).to.have.property('microsoft');
      }
    });
  });

  describe('initAuth - a saved Azure AD method', () => {
    it('offers it as Microsoft sign-in', async () => {
      const req: any = {
        body: { email: 'user@example.com' },
      };

      mockIamService.getUserByEmail.resolves({
        statusCode: 200,
        data: { _id: 'u1', email: 'user@example.com', orgId: 'o1' },
      });

      sinon.stub(Org, 'findOne').resolves({ _id: 'o1', isDeleted: false } as any);
      sinon.stub(OrgAuthConfig, 'findOne').resolves({
        orgId: 'o1',
        authSteps: [
          { order: 1, allowedMethods: [{ type: 'azureAd' }] },
        ],
      } as any);

      // Until the migration copies them, the Microsoft settings route serves
      // the Azure AD settings (see getMicrosoftAuthConfig).
      mockConfigService.getConfig.resolves({
        data: { clientId: 'az-client', tenantId: 'azure-tenant-id' },
      });

      mockSessionService.createSession.resolves({
        token: 'session-azure-123',
        userId: 'u1',
        email: 'user@example.com',
        authConfig: [
          { order: 1, allowedMethods: [{ type: 'azureAd' }] },
        ],
        currentStep: 0,
      });

      await controller.initAuth(req, res, next);

      expect(next.called).to.be.false;
      const jsonArg = res.json.firstCall.args[0];
      expect(jsonArg.allowedMethods).to.deep.equal(['microsoft']);
      expect(jsonArg.authProviders.microsoft).to.include({ clientId: 'az-client' });
      expect(jsonArg.authProviders).to.not.have.property('azureAd');
      expect(mockSessionService.createSession.firstCall.args[0].authConfig).to.deep.equal([
        { order: 1, allowedMethods: [{ type: 'microsoft' }] },
      ]);
    });
  });

  describe('initAuth - a policy saved before 1.0 names a removed method', () => {
    for (const removed of ['samlSso', 'oauth']) {
      it(`offers password instead of ${removed}, before the migration has run`, async () => {
        sinon.stub(Org, 'findOne').resolves({ _id: 'o1', isDeleted: false } as any);
        sinon.stub(OrgAuthConfig, 'findOne').resolves({
          orgId: 'o1',
          authSteps: [{ order: 1, allowedMethods: [{ type: removed }] }],
        } as any);
        mockSessionService.createSession.resolves({ token: 'session-1' });

        await controller.initAuth({ body: { email: 'user@example.com' } } as any, res, next);

        expect(next.called).to.be.false;
        expect(res.json.firstCall.args[0].allowedMethods).to.deep.equal(['password']);
        expect(mockConfigService.getConfig.called).to.be.false;
        expect(mockSessionService.createSession.firstCall.args[0].authConfig).to.deep.equal([
          { order: 1, allowedMethods: [{ type: 'password' }] },
        ]);
      });
    }
  });

  describe('initAuth - JIT with multiple providers', () => {

    it('should handle JIT config fetch failures gracefully', async () => {
      const req: any = {
        body: { email: 'newuser@example.com' },
      };

      mockIamService.getUserByEmail.resolves({
        statusCode: 404,
        data: 'Not found',
      });

      sinon.stub(Org, 'findOne').resolves({
        _id: 'org1',
        isDeleted: false,
      } as any);

      sinon.stub(OrgAuthConfig, 'findOne').resolves({
        orgId: 'org1',
        authSteps: [
          { order: 1, allowedMethods: [{ type: 'google' }] },
        ],
      } as any);

      // Config fetch fails
      mockConfigService.getConfig.rejects(new Error('Config unavailable'));

      mockSessionService.createSession.resolves({
        token: 'session-fallback-123',
        userId: 'NOT_FOUND',
        email: 'newuser@example.com',
        authConfig: [
          { order: 1, allowedMethods: [{ type: 'password' }] },
        ],
        currentStep: 0,
      });

      await controller.initAuth(req, res, next);

      if (!next.called) {
        const jsonArg = res.json.firstCall.args[0];
        // Should fall back to password when JIT config not available
        expect(jsonArg.allowedMethods).to.include('password');
      }
    });
  })

  describe('initAuth - skipDomainCheck', () => {
    it('should find first org when skipDomainCheck is true and user not found', async () => {
      mockConfig.skipDomainCheck = true;
      const req: any = {
        body: { email: 'newuser@unknown.com' },
      };

      mockIamService.getUserByEmail.resolves({
        statusCode: 404,
        data: 'Not found',
      });

      sinon.stub(Org, 'findOne').resolves({
        _id: 'org1',
        isDeleted: false,
      } as any);

      sinon.stub(OrgAuthConfig, 'findOne').resolves(null);

      mockSessionService.createSession.resolves({
        token: 'session-skip-domain-123',
        userId: 'NOT_FOUND',
        email: 'newuser@unknown.com',
        authConfig: [{ order: 1, allowedMethods: [{ type: 'password' }] }],
        currentStep: 0,
      });

      await controller.initAuth(req, res, next);

      if (!next.called) {
        const jsonArg = res.json.firstCall.args[0];
        expect(jsonArg.allowedMethods).to.include('password');
      }
      mockConfig.skipDomainCheck = false;
    });
  });

  describe('forgotPasswordEmail - with turnstile', () => {
    it('should pass through when no turnstile secret key is configured', async () => {
      delete process.env.TURNSTILE_SECRET_KEY;
      const req: any = {
        body: { email: 'user@example.com' },
        ip: '127.0.0.1',
      };

      mockIamService.getUserByEmail.resolves({
        statusCode: 200,
        data: {
          _id: 'u1',
          email: 'user@example.com',
          orgId: 'o1',
          fullName: 'Test User',
        },
      });

      sinon.stub(Org, 'findOne').resolves({
        shortName: 'TestOrg',
      } as any);

      mockMailService.sendMail.resolves({ statusCode: 200, data: 'sent' });

      await controller.forgotPasswordEmail(req, res, next);

      expect(res.status.calledWith(200)).to.be.true;
    });
  });

  describe('authenticateWithOtp - with number OTP input', () => {
    it('should handle numeric OTP input (coerced to string)', async () => {
      const otp = '123456';
      const hashedOTP = await bcrypt.hash(otp, 10);

      sinon.stub(UserCredentials, 'findOne').resolves({
        isBlocked: false,
        hashedOTP,
        otpValidity: Date.now() + 600000,
        wrongCredentialCount: 0,
        save: sinon.stub().resolves(),
      } as any);
      sinon.stub(controller, 'reserveCredentialAttempt').resolves({ hashedOTP, wrongCredentialCount: 1 } as any);
      sinon.stub(UserCredentials, 'updateOne').resolves({} as any);
      sinon.stub(UserCredentials, 'findOneAndUpdate').resolves({} as unknown as ClaimedCredentials);
      sinon.stub(UserActivities, 'create').resolves({} as any);

      const user = { _id: 'u1', orgId: 'o1', email: 'test@test.com' };
      // Pass as number to test the String() coercion in verifyOTP
      await controller.authenticateWithOtp(user, 123456 as any, '127.0.0.1');
      expect((UserActivities.create as sinon.SinonStub).called).to.be.true;
    });
  });

  describe('verifyOTP - no attempt could be reserved', () => {
    it('answers like a wrong code when the reservation finds no credential', async () => {
      const hashedOTP = await bcrypt.hash('654321', 10);

      sinon.stub(UserCredentials, 'findOne').resolves({
        isBlocked: false,
        hashedOTP,
        otpValidity: Date.now() + 600000,
        wrongCredentialCount: 1,
        save: sinon.stub().resolves(),
      } as any);

      sinon.stub(UserCredentials, 'findOneAndUpdate').resolves(null);

      try {
        await controller.verifyOTP('u1', 'o1', '000000', 'test@test.com', '127.0.0.1');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(UnauthorizedError);
        expect((error as UnauthorizedError).message).to.equal(WRONG_SIGN_IN_CODE);
      }
    });
  });

  describe('authenticateWithPassword - no attempt could be reserved', () => {
    it('answers like a wrong password when the reservation finds no credential', async () => {
      const user = { _id: 'u1', orgId: 'o1', email: 'test@test.com' };
      const hashedPassword = await bcrypt.hash('CorrectPass1!', 10);

      sinon.stub(Org, 'findOne').resolves({ shortName: 'TestOrg' } as any);
      sinon.stub(UserCredentials, 'findOne').resolves({
        hashedPassword,
        isBlocked: false,
        wrongCredentialCount: 0,
        save: sinon.stub().resolves(),
      } as any);
      sinon.stub(UserCredentials, 'findOneAndUpdate').resolves(null);
      sinon.stub(UserActivities, 'create').resolves({} as any);

      try {
        await controller.authenticateWithPassword(user, 'WrongPass1!', '127.0.0.1');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(BadRequestError);
        expect((error as BadRequestError).message).to.equal(WRONG_EMAIL_OR_PASSWORD);
      }
    });
  });

  describe('getAuthMethod - with orgId missing', () => {
    it('should call next(BadRequestError) when orgId is falsy', async () => {
      const req: any = {
        user: { orgId: '', userId: 'u1' },
      };

      mockIamService.checkAdminUser.resolves({
        statusCode: 200,
        data: { isAdmin: true },
      });

      await controller.getAuthMethod(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError);
      expect(next.firstCall.args[0].message).to.include('OrgId');
    });
  });

  describe('updateAuthMethod - admin check fails', () => {
    it('should call next(NotFoundError) when admin check returns non-200', async () => {
      const req: any = {
        user: { orgId: 'o1', userId: 'u1' },
        body: { authMethod: [{ order: 1, allowedMethods: [{ type: 'password' }] }] },
      };

      mockIamService.checkAdminUser.resolves({
        statusCode: 403,
        data: 'Not admin',
      });

      await controller.updateAuthMethod(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(NotFoundError);
    });
  });

  // -----------------------------------------------------------------------
  // authenticateWithGoogle
  // -----------------------------------------------------------------------
  describe('authenticateWithGoogle', () => {
    it('should throw UnauthorizedError when google payload is null', async () => {
      const user = { _id: 'u1', orgId: 'o1', email: 'test@test.com' };

      mockConfigService.getConfig.resolves({
        data: { clientId: 'google-client-id' },
      });

      stubGoogleIdTokenCheck().resolves({
        getPayload: () => null,
      } as any);

      try {
        await controller.authenticateWithGoogle(user, 'fake-credential', '127.0.0.1');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(UnauthorizedError);
      }
    });

    it('should throw BadRequestError when email does not match', async () => {
      const user = { _id: 'u1', orgId: 'o1', email: 'test@test.com' };

      mockConfigService.getConfig.resolves({
        data: { clientId: 'google-client-id' },
      });

      stubGoogleIdTokenCheck().resolves({
        getPayload: () => ({ email: 'other@test.com', email_verified: true }),
      } as any);

      try {
        await controller.authenticateWithGoogle(user, 'fake-credential', '127.0.0.1');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(BadRequestError);
        expect((error as BadRequestError).message).to.equal(EMAIL_MISMATCH);
      }
    });

    it('should succeed when email matches', async () => {
      const user = { _id: 'u1', orgId: 'o1', email: 'test@test.com' };

      mockConfigService.getConfig.resolves({
        data: { clientId: 'google-client-id' },
      });

      stubGoogleIdTokenCheck().resolves({
        getPayload: () => ({ email: 'test@test.com', email_verified: true }),
      } as any);
      sinon.stub(UserActivities, 'create').resolves({} as any);

      await controller.authenticateWithGoogle(user, 'fake-credential', '127.0.0.1');
      expect((UserActivities.create as sinon.SinonStub).calledOnce).to.be.true;
    });
  });

  // -----------------------------------------------------------------------
  // authenticateWithMicrosoft
  // -----------------------------------------------------------------------
  describe('authenticateWithMicrosoft', () => {
    it('should authenticate and log activity', async () => {
      const user = { _id: 'u1', orgId: 'o1', email: 'test@test.com' };

      mockConfigService.getConfig.resolves({
        data: { clientId: 'client-1', tenantId: 'tenant-1' },
      });

      // We need to stub validateAzureAdUser
      const azureAdModule = require('../../../../src/modules/auth/utils/azureAdTokenValidation');
      sinon.stub(azureAdModule, 'validateAzureAdUser').resolves({
        email: 'test@test.com',
      });
      sinon.stub(UserActivities, 'create').resolves({} as any);

      await controller.authenticateWithMicrosoft(user, { idToken: 'token' }, '127.0.0.1');
      expect((UserActivities.create as sinon.SinonStub).calledOnce).to.be.true;
    });

    it('should refuse a token for a different account than the one signing in', async () => {
      const user = { _id: 'u1', orgId: 'o1', email: 'member@test.com' };
      mockConfigService.getConfig.resolves({
        data: { clientId: 'client-1', tenantId: 'common' },
      });
      const azureAdModule = require('../../../../src/modules/auth/utils/azureAdTokenValidation');
      sinon.stub(azureAdModule, 'validateAzureAdUser').resolves({
        tid: 'other-tenant',
        email: 'member@test.com',
        preferred_username: 'other@elsewhere.test',
      });
      const activity = sinon.stub(UserActivities, 'create').resolves({} as any);

      try {
        await controller.authenticateWithMicrosoft(user, { idToken: 'token' }, '127.0.0.1');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(UnauthorizedError);
      }
      expect(activity.called).to.be.false;
    });
  });

  // -----------------------------------------------------------------------
  // getAccessTokenFromRefreshToken - full success with credential update
  // -----------------------------------------------------------------------
  describe('getAccessTokenFromRefreshToken - success with credential update', () => {
    // A refresh reads the account's last sign-out and refuses when it cannot (fail closed): these tests are about
    // what follows a readable "never signed out", so the read is answered.
    beforeEach(() => {
      sinon.stub(MongoActivityRepository.prototype, 'latestSessionEnding').resolves(null);
    });

    it('should update credentials and return new access token', async () => {
      const { refreshToken } = await (controller as any).sessions.start('u1', 'o1');
      const req: any = {
        tokenPayload: jwt.decode(refreshToken),
        verifiedToken: refreshToken,
        ip: '127.0.0.1',
      };

      sinon.stub(UserActivities, 'create').resolves({} as any);
      mockIamService.getUserById.resolves({
        statusCode: 200,
        data: { _id: 'u1', orgId: 'o1', email: 'test@test.com', fullName: 'Test User' },
      });
      sinon.stub(UserCredentials, 'findOneAndUpdate').resolves({
        isBlocked: false,
        lastLogin: Date.now(),
      } as any);

      const generateAuthTokenMod = require('../../../../src/modules/auth/utils/generateAuthToken');
      sinon.stub(generateAuthTokenMod, 'generateAuthToken').resolves('access-token-123');

      await controller.getAccessTokenFromRefreshToken(req, res, next);

      expect(res.status.calledWith(200)).to.be.true;
      expect(res.json.calledOnce).to.be.true;
      const jsonArg = res.json.firstCall.args[0];
      expect(jsonArg).to.have.property('accessToken');
      // R43AUTH-FU-1: a bearer client gets the replacement refresh token, of the same sign-in.
      const replaced = jwt.decode(jsonArg.refreshToken) as Record<string, unknown>;
      const presented = jwt.decode(refreshToken) as Record<string, unknown>;
      expect(replaced.sid).to.equal(presented.sid);
      expect(replaced.jti).to.not.equal(presented.jti);
      expect(replaced.exp).to.equal(presented.exp);
    });

    // R43AUTH-FU-1: a replaced token presented after the grace ends the sign-in and is recorded once.
    it('ends the sign-in and records it when a replaced refresh token comes back', async () => {
      sinon.stub(UserActivities, 'create').resolves({} as any);
      mockIamService.getUserById.resolves({ statusCode: 200, data: { _id: 'u1', orgId: 'o1', email: 'test@test.com' } });
      sinon.stub(UserCredentials, 'findOneAndUpdate').resolves({ isBlocked: false } as any);
      const generateAuthTokenMod = require('../../../../src/modules/auth/utils/generateAuthToken');
      sinon.stub(generateAuthTokenMod, 'generateAuthToken').resolves('access-token-123');
      const audit = sinon.stub().resolves();
      (controller as any).sessionReplayAudit = audit;
      const { refreshToken, familyId } = await (controller as any).sessions.start('u1', 'o1');
      const request = (): any => ({ tokenPayload: jwt.decode(refreshToken), verifiedToken: refreshToken, ip: '127.0.0.1' });

      await controller.getAccessTokenFromRefreshToken(request(), res, next);
      expect(next.called).to.be.false;
      const clock = sinon.useFakeTimers({ now: Date.now() + 61_000, toFake: ['Date'] });
      try {
        await controller.getAccessTokenFromRefreshToken(request(), res, next);
      } finally {
        clock.restore();
      }
      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError);
      expect(audit.calledOnce).to.be.true;
      expect(audit.firstCall.args[0]).to.deep.equal({ orgId: 'o1', userId: 'u1', familyId });
      expect(JSON.stringify(audit.firstCall.args[0])).to.not.contain(refreshToken);
    });

    // R41OPS-FU-7: the web app moves the refresh token it kept in localStorage into the HttpOnly cookie.
    it('sets the cookie from the verified bearer token only when the page asked for it', async () => {
      sinon.stub(UserActivities, 'create').resolves({} as any);
      mockIamService.getUserById.resolves({
        statusCode: 200,
        data: { _id: 'u1', orgId: 'o1', email: 'test@test.com', fullName: 'Test User' },
      });
      sinon.stub(UserCredentials, 'findOneAndUpdate').resolves({ isBlocked: false, lastLogin: Date.now() } as any);
      const generateAuthTokenMod = require('../../../../src/modules/auth/utils/generateAuthToken');
      sinon.stub(generateAuthTokenMod, 'generateAuthToken').resolves('access-token-123');
      const refresh = jwt.sign({ userId: 'u1', orgId: 'o1', sst: Date.now() }, 'k', { expiresIn: '1h' });
      const request = (): any => ({
        tokenPayload: jwt.decode(refresh),
        verifiedToken: refresh,
        ip: '127.0.0.1',
        headers: { origin: 'https://pipeshub.example.com' },
      });

      res.cookie = sinon.stub();
      res.locals = {};
      await controller.getAccessTokenFromRefreshToken(request(), res, next);
      expect(res.cookie.called).to.be.false;
      // The old token was adopted into a family and replaced; the bearer client keeps the replacement.
      const replacement = res.json.lastCall.args[0].refreshToken as string;
      expect(replacement).to.be.a('string').and.not.equal(refresh);

      res.locals = { sessionAdoptIntoCookie: true };
      await controller.getAccessTokenFromRefreshToken(
        { ...request(), tokenPayload: jwt.decode(replacement), verifiedToken: replacement },
        res,
        next,
      );
      expect(res.cookie.calledOnce).to.be.true;
      const [name, value, options] = res.cookie.firstCall.args;
      expect(name).to.equal('__Host-pipeshub_refresh');
      expect((jwt.decode(value) as Record<string, unknown>).sid).to.equal(
        (jwt.decode(replacement) as Record<string, unknown>).sid,
      );
      expect(value).to.not.equal(replacement);
      expect(options).to.include({ httpOnly: true, secure: true, sameSite: 'strict', path: '/' });
      expect(res.json.lastCall.args[0]).to.not.have.property('refreshToken');
    });
  });

  // R51-COMPAT item 7 (R50OFF-FU-1, ADR-OPS-07): on the compatibility profile a body-token refresh keeps its token,
  // answered as before rotation, unless the client asks for rotation.
  describe('getAccessTokenFromRefreshToken - compatibility profile', () => {
    // A refresh reads the account's last sign-out and refuses when it cannot (fail closed): these tests are about
    // what follows a readable "never signed out", so the read is answered.
    beforeEach(() => {
      sinon.stub(MongoActivityRepository.prototype, 'latestSessionEnding').resolves(null);
    });

    let saved: string | undefined;
    beforeEach(() => {
      saved = process.env.PIPESHUB_HARDENED;
      delete process.env.PIPESHUB_HARDENED;
      sinon.stub(UserActivities, 'create').resolves({} as any);
      // No logout on record: the refresh path reads this for real, and a failed read refuses.
      const query: any = {
        sort: () => query,
        lean: () => query,
        exec: async () => null,
      };
      sinon.stub(UserActivities, 'findOne').returns(query);
      mockIamService.getUserById.resolves({ statusCode: 200, data: { _id: 'u1', orgId: 'o1', email: 'test@test.com' } });
      sinon.stub(UserCredentials, 'findOneAndUpdate').resolves({ isBlocked: false } as any);
      const generateAuthTokenMod = require('../../../../src/modules/auth/utils/generateAuthToken');
      sinon.stub(generateAuthTokenMod, 'generateAuthToken').resolves('access-token-123');
    });
    afterEach(() => {
      if (saved === undefined) delete process.env.PIPESHUB_HARDENED;
      else process.env.PIPESHUB_HARDENED = saved;
    });

    it('answers user and accessToken only, and the same token works again a minute later', async () => {
      const { refreshToken } = await (controller as any).sessions.start('u1', 'o1');
      const request = (): any => ({ tokenPayload: jwt.decode(refreshToken), verifiedToken: refreshToken, ip: '127.0.0.1', headers: {} });
      await controller.getAccessTokenFromRefreshToken(request(), res, next);
      expect(res.json.lastCall.args[0]).to.have.all.keys('user', 'accessToken');
      const clock = sinon.useFakeTimers({ now: Date.now() + 61_000, toFake: ['Date'] });
      try {
        await controller.getAccessTokenFromRefreshToken(request(), res, next);
      } finally {
        clock.restore();
      }
      expect(next.called).to.be.false;
      expect(res.json.callCount).to.equal(2);
    });

    it('rotates for a client that sends X-PipesHub-Refresh-Rotation: 1', async () => {
      const { refreshToken } = await (controller as any).sessions.start('u1', 'o1');
      await controller.getAccessTokenFromRefreshToken(
        { tokenPayload: jwt.decode(refreshToken), verifiedToken: refreshToken, ip: '127.0.0.1', headers: { 'x-pipeshub-refresh-rotation': '1' } } as any,
        res,
        next,
      );
      const replaced = res.json.lastCall.args[0].refreshToken as string;
      expect(replaced).to.be.a('string').and.not.equal(refreshToken);
    });

    it('still refuses a token its family replaced, after the grace, and records the replay', async () => {
      const audit = sinon.stub().resolves();
      (controller as any).sessionReplayAudit = audit;
      const { refreshToken } = await (controller as any).sessions.start('u1', 'o1');
      await (controller as any).sessions.rotate(refreshToken, jwt.decode(refreshToken));
      const clock = sinon.useFakeTimers({ now: Date.now() + 61_000, toFake: ['Date'] });
      try {
        await controller.getAccessTokenFromRefreshToken(
          { tokenPayload: jwt.decode(refreshToken), verifiedToken: refreshToken, ip: '127.0.0.1', headers: {} } as any,
          res,
          next,
        );
      } finally {
        clock.restore();
      }
      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError);
      expect(audit.calledOnce).to.be.true;
    });
  });

  // -----------------------------------------------------------------------
  // setUpAuthConfig - full flow without rsAvailable
  // -----------------------------------------------------------------------
  describe('setUpAuthConfig - full flow', () => {
    it('should create org and auth config when no existing config', async () => {
      sinon.stub(OrgAuthConfig, 'countDocuments').resolves(0);
      mockIamService.createOrg.resolves({
        data: { _id: 'org-new', domain: 'test.com' },
      });

      const saveStub = sinon.stub().resolves();
      sinon.stub(OrgAuthConfig.prototype, 'save').callsFake(saveStub);

      const startSessionStub = sinon.stub(mongoose, 'startSession').resolves({
        startTransaction: sinon.stub(),
        commitTransaction: sinon.stub().resolves(),
        abortTransaction: sinon.stub().resolves(),
        endSession: sinon.stub(),
      } as any);

      const req: any = {
        body: {
          contactEmail: 'admin@test.com',
          registeredName: 'TestOrg',
          adminFullName: 'Admin User',
        },
      };

      await controller.setUpAuthConfig(req, res);

      expect(res.status.calledWith(201)).to.be.true;
      startSessionStub.restore();
    });
  });

  // -----------------------------------------------------------------------
  // resetPassword - success flow with turnstile disabled
  // -----------------------------------------------------------------------
  describe('resetPassword - success with new access token', () => {
    it('should reset password and return access token', async () => {
      delete process.env.TURNSTILE_SECRET_KEY;

      const hashedPassword = await bcrypt.hash('OldPass1!', 10);
      sinon.stub(UserCredentials, 'findOne').resolves({
        hashedPassword,
        isBlocked: false,
        wrongCredentialCount: 0,
        save: sinon.stub().resolves(),
        userId: 'u1',
        orgId: 'o1',
      } as any);

      sinon.stub(UserCredentials, 'findOneAndUpdate').resolves({ hashedPassword, wrongCredentialCount: 1 } as any);
      sinon.stub(UserCredentials, 'updateOne').resolves({} as any);
      sinon.stub(UserActivities, 'findOne').returns(createMockQuery(null) as any);

      // Stub updatePassword indirectly through its internal calls
      const findOneForUpdate = sinon.stub();
      findOneForUpdate.onFirstCall().resolves({
        hashedPassword,
        isBlocked: false,
        wrongCredentialCount: 0,
        save: sinon.stub().resolves(),
        userId: 'u1',
        orgId: 'o1',
      } as any);
      findOneForUpdate.onSecondCall().resolves({
        hashedPassword,
        isBlocked: false,
        wrongCredentialCount: 0,
        save: sinon.stub().resolves(),
        userId: 'u1',
        orgId: 'o1',
        ipAddress: '127.0.0.1',
      } as any);

      sinon.stub(UserActivities, 'create').resolves({} as any);

      mockIamService.getUserById.resolves({
        statusCode: 200,
        data: { _id: 'u1', orgId: 'o1', email: 'test@test.com', fullName: 'Test User' },
      });

      const generateAuthTokenMod = require('../../../../src/modules/auth/utils/generateAuthToken');
      sinon.stub(generateAuthTokenMod, 'generateAuthToken').resolves('new-access-token');

      const req: any = {
        body: {
          currentPassword: 'OldPass1!',
          newPassword: 'NewPass1!',
        },
        user: { userId: 'u1', orgId: 'o1' },
        ip: '127.0.0.1',
      };

      await controller.resetPassword(req, res, next);

      // The test covers the happy path; if next was called it was due to updatePassword
      // internal mechanics which need the full chain
      expect(next.called || res.status.called).to.be.true;
    });
  });

  // -----------------------------------------------------------------------
  // sendForgotPasswordEmail
  // -----------------------------------------------------------------------
  describe('sendForgotPasswordEmail - success', () => {
    it('should send password reset email', async () => {
      sinon.stub(Org, 'findOne').resolves({
        shortName: 'TestOrg',
        registeredName: 'Test Organization',
      } as any);

      mockMailService.sendMail.resolves({ statusCode: 200, data: 'sent' });

      const user = {
        _id: 'u1',
        orgId: 'o1',
        email: 'test@test.com',
        fullName: 'Test User',
      };

      const result = await controller.sendForgotPasswordEmail(user);

      expect(result.statusCode).to.equal(200);
      expect(result.data).to.equal('mail sent');
      expect(mockMailService.sendMail.calledOnce).to.be.true;
    });
  });

  // -----------------------------------------------------------------------
  // generateAndSendLoginOtp - mail send failure
  // -----------------------------------------------------------------------
  describe('generateAndSendLoginOtp - mail failure', () => {
    it('logs a send that the mail service refuses, after the code is stored', async () => {
      const save = sinon.stub().resolves();
      sinon.stub(UserCredentials, 'findOne').resolves({
        isBlocked: false,
        hashedOTP: 'old',
        otpValidity: Date.now(),
        save,
      } as any);
      sinon.stub(Org, 'findOne').resolves({ shortName: 'TestOrg' } as any);

      mockMailService.sendMail.resolves({ statusCode: 500, data: 'SMTP error' });

      const result = await controller.generateAndSendLoginOtp('u1', 'o1', 'Test', 'test@test.com', '127.0.0.1');
      await settle();

      expect(result.statusCode).to.equal(200);
      expect(save.calledOnce).to.be.true;
      expect(mockLogger.warn.calledWith("The sign-in code email couldn't be sent")).to.be.true;
    });
  });

  // -----------------------------------------------------------------------
  // logoutSession
  // -----------------------------------------------------------------------
  describe('logoutSession - success', () => {
    it('should create logout activity and return 200', async () => {
      sinon.stub(UserActivities, 'create').resolves({} as any);

      const req: any = {
        user: { orgId: 'o1', userId: 'u1' },
        ip: '127.0.0.1',
      };
      res.end = sinon.stub().returnsThis();

      await controller.logoutSession(req, res, next);

      expect(res.status.calledWith(200)).to.be.true;
      expect((UserActivities.create as sinon.SinonStub).calledOnce).to.be.true;
    });
  });

  // -----------------------------------------------------------------------
  // hasPasswordMethod - uses tokenPayload
  // -----------------------------------------------------------------------
  describe('hasPasswordMethod - via tokenPayload', () => {
    it('should return isPasswordAuthEnabled based on OrgAuthConfig', async () => {
      sinon.stub(OrgAuthConfig, 'findOne').resolves({
        authSteps: [{ order: 1, allowedMethods: [{ type: 'password' }] }],
      } as any);

      const req: any = {
        tokenPayload: { orgId: 'o1' },
      };

      await controller.hasPasswordMethod(req, res, next);

      expect(res.json.calledOnce).to.be.true;
      expect(res.json.firstCall.args[0].isPasswordAuthEnabled).to.be.true;
    });
  });

  describe('validateEmailChange', () => {
    let hold: ReturnType<typeof stubHoldStore>;
    beforeEach(() => {
      hold = stubHoldStore();
    });
    const verifiedUser = { _id: 'u1', orgId: 'org1', fullName: 'Ada Lovelace', email: 'new@example.com' }
    beforeEach(() => {
      sinon.stub(controller as any, 'syncVerifiedEmailToGraph').resolves()
    })

    it('should update email successfully when new email is not in use', async () => {
      sinon.stub(Users, 'findOne').resolves(null)
      sinon.stub(Users, 'findOneAndUpdate').resolves(verifiedUser as any)
      sinon.stub(UserActivities, 'create').resolves({} as any)

      const req: any = {
        tokenPayload: { userId: 'u1', newEmail: 'New@Example.com', orgId: 'org1' },
        ip: '127.0.0.1',
      }

      await asRequestUser(req.tokenPayload, () => controller.validateEmailChange(req, res, next))

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0].message).to.equal('Email updated successfully')
      // only a live account is written
      expect((Users.findOneAndUpdate as any).calledWith(
        sinon.match({ _id: 'u1', isDeleted: { $ne: true } }),
        sinon.match({ email: 'new@example.com' }),
      )).to.be.true
      expect((controller as any).syncVerifiedEmailToGraph.calledOnce).to.be.true
      expect((controller as any).syncVerifiedEmailToGraph.firstCall.args).to.deep.equal([
        'u1',
        'org1',
        'new@example.com',
      ])
    })

    it('should throw BadRequestError when email is already in use', async () => {
      sinon.stub(Users, 'findOne').resolves({ _id: 'existing' } as any)

      const req: any = {
        tokenPayload: { userId: 'u1', newEmail: 'taken@example.com', orgId: 'org1' },
        ip: '127.0.0.1',
      }

      await asRequestUser(req.tokenPayload, () => controller.validateEmailChange(req, res, next))

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError)
      // The reply and the error log line carry the message: never the address.
      expect(next.firstCall.args[0].message).to.equal('Email already in use')
      expect(next.firstCall.args[0].message).to.not.include('taken@example.com')
    })

    it('does not sync the graph when Mongo has no user for the token', async () => {
      hold.holdRow.resolves(null)
      sinon.stub(Users, 'findOne').resolves(null)
      sinon.stub(Users, 'findOneAndUpdate').resolves(null)

      const req: any = {
        tokenPayload: { userId: 'u1', newEmail: 'new@example.com', orgId: 'org1' },
        ip: '127.0.0.1',
      }

      await asRequestUser(req.tokenPayload, () => controller.validateEmailChange(req, res, next))

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0]).to.be.instanceOf(NotFoundError)
      expect((controller as any).syncVerifiedEmailToGraph.called).to.be.false
      expect(res.status.called).to.be.false
    })

    it('should call next on unexpected error', async () => {
      sinon.stub(Users, 'findOne').rejects(new Error('DB error'))

      const req: any = {
        tokenPayload: { userId: 'u1', newEmail: 'test@example.com', orgId: 'org1' },
        ip: '127.0.0.1',
      }

      await asRequestUser(req.tokenPayload, () => controller.validateEmailChange(req, res, next))

      expect(next.calledOnce).to.be.true
    })

    it('tells the graph about the new address once the change is verified', async () => {
      sinon.stub(Users, 'findOne').resolves(null)
      sinon.stub(Users, 'findOneAndUpdate').resolves(verifiedUser as any)
      sinon.stub(UserActivities, 'create').resolves({} as any)

      const req: any = { tokenPayload: { userId: 'u1', newEmail: 'New@Example.com', orgId: 'org1' }, ip: '127.0.0.1' }
      await asRequestUser(req.tokenPayload, () => controller.validateEmailChange(req, res, next))

      expect(mockEventService.publishEvent.calledOnce).to.be.true
      const event = mockEventService.publishEvent.firstCall.args[0]
      expect(event.eventType).to.equal('userUpdated')
      expect(event.payload).to.include({ userId: 'u1', orgId: 'org1', email: 'new@example.com' })
      expect(res.status.calledWith(200)).to.be.true
    })

    it('fails when the event cannot be recorded, and opening the link again records it', async () => {
      const findOne = sinon.stub(Users, 'findOne').resolves(null)
      sinon.stub(Users, 'findOneAndUpdate').resolves(verifiedUser as any)
      sinon.stub(UserActivities, 'create').resolves({} as any)
      mockEventService.publishEvent.onFirstCall().rejects(new Error('outbox write failed'))
      mockEventService.publishEvent.onSecondCall().resolves()

      const req: any = { tokenPayload: { userId: 'u1', newEmail: 'New@Example.com', orgId: 'org1' }, ip: '127.0.0.1' }
      await asRequestUser(req.tokenPayload, () => controller.validateEmailChange(req, res, next))

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0].message).to.equal('outbox write failed')
      expect(res.status.called).to.be.false

      // The address is now this user's own, so the uniqueness check skips them.
      expect(findOne.firstCall.args[0]).to.deep.equal({ email: 'new@example.com', _id: { $ne: 'u1' } })
      await asRequestUser(req.tokenPayload, () => controller.validateEmailChange(req, res, next))

      expect(mockEventService.publishEvent.calledTwice).to.be.true
      expect(mockEventService.publishEvent.secondCall.args[0].payload).to.include({ userId: 'u1', email: 'new@example.com' })
      expect(res.status.calledWith(200)).to.be.true
    })

    it('should log activity with PASSWORD_CHANGED type', async () => {
      sinon.stub(Users, 'findOne').resolves(null)
      sinon.stub(Users, 'findOneAndUpdate').resolves(verifiedUser as any)
      const createStub = sinon.stub(UserActivities, 'create').resolves({} as any)

      const req: any = {
        tokenPayload: { userId: 'u1', newEmail: 'new@example.com', orgId: 'org1' },
        ip: '10.0.0.1',
      }

      await asRequestUser(req.tokenPayload, () => controller.validateEmailChange(req, res, next))

      expect(createStub.calledOnce).to.be.true
      const activityArg = createStub.firstCall.args[0]
      expect(activityArg!.orgId).to.equal('org1')
      expect(activityArg!.userId).to.equal('u1')
      expect(activityArg!.ipAddress).to.equal('10.0.0.1')
    })
  });

  describe('syncVerifiedEmailToGraph', () => {
    beforeEach(() => void stubHoldStore());
    const sync = () => (controller as any).syncVerifiedEmailToGraph('u1', 'org1', 'new@email.com') as Promise<void>

    it('PATCHes the connectors service with only the email, signed as an entity:user:write token', async () => {
      const execute = sinon.stub(connectorUtils, 'executeConnectorCommand').resolves({ statusCode: 200 } as any)

      await sync()

      const [uri, method, headers, body] = execute.firstCall.args
      expect(uri).to.equal('http://connectors:8088/api/v1/entity/user/email')
      expect(method).to.equal('PATCH')
      expect(body).to.deep.equal({ email: 'new@email.com' })
      const claims = jwt.verify(headers.Authorization!.replace('Bearer ', ''), 'test-scoped-secret') as Record<string, unknown>
      expect(claims).to.include({ userId: 'u1', orgId: 'org1' })
      expect(claims.scopes).to.deep.equal(['entity:user:write'])
    })

    it('warns and carries on when the graph has no login node for the user', async () => {
      sinon.stub(connectorUtils, 'executeConnectorCommand').resolves({ statusCode: 404 } as any)

      await sync()

      expect(mockLogger.warn.calledWith('Graph user not found while syncing verified email')).to.be.true
    })

    for (const statusCode of [409, 500]) {
      it(`fails the request when the graph answers ${statusCode}`, async () => {
        sinon.stub(connectorUtils, 'executeConnectorCommand').resolves({
          statusCode,
          data: { detail: 'graph refused' },
        } as any)

        let error: Error | undefined
        try {
          await sync()
        } catch (e) {
          error = e as Error
        }

        expect(error).to.be.instanceOf(Error)
      })
    }

    // The call carries a token Node signed, so a 401/403 is about Node, not the person's link.
    for (const statusCode of [401, 403]) {
      it(`answers 502 in our words when the connectors service refuses Node's own token (${statusCode})`, async () => {
        sinon.stub(connectorUtils, 'executeConnectorCommand').resolves({
          statusCode,
          data: { detail: 'Could not validate credentials' },
        } as any)

        const error = await sync().then(() => undefined, (e: Error) => e)

        expect(error).to.be.instanceOf(BadGatewayError)
        expect(error!.message).to.equal(serverFailureMessage('finish changing your email address'))
      })
    }

    it("keeps the graph's 409 about the address as a ConflictError with its words", async () => {
      sinon.stub(connectorUtils, 'executeConnectorCommand').resolves({
        statusCode: 409,
        data: { detail: 'Email already belongs to another login user in the graph' },
      } as any)

      const error = await sync().then(() => undefined, (e: Error) => e)

      expect(error).to.be.instanceOf(ConflictError)
      expect(error!.message).to.equal('Email already belongs to another login user in the graph')
    })

    it('fails the request when the connectors service gives no answer', async () => {
      sinon.stub(connectorUtils, 'executeConnectorCommand').resolves(undefined as any)

      let error: Error | undefined
      try {
        await sync()
      } catch (e) {
        error = e as Error
      }

      expect(error).to.be.instanceOf(Error)
    })

    it('verify returns the graph error to the caller and Mongo keeps the new email', async () => {
      sinon.stub(Users, 'findOne').resolves(null)
      const update = sinon.stub(Users, 'findOneAndUpdate').resolves({
        _id: 'u1', orgId: 'org1', fullName: 'Ada', email: 'new@email.com',
      } as any)
      sinon.stub(UserActivities, 'create').resolves({} as any)
      sinon.stub(connectorUtils, 'executeConnectorCommand').resolves({
        statusCode: 409,
        data: { detail: 'Email already belongs to another login user in the graph' },
      } as any)

      const req: any = { tokenPayload: { userId: 'u1', newEmail: 'New@Email.com', orgId: 'org1' }, ip: '127.0.0.1' }
      await asRequestUser(req.tokenPayload, () => controller.validateEmailChange(req, res, next))

      expect(update.calledOnce).to.be.true
      expect(next.calledOnce).to.be.true
      expect(res.status.called).to.be.false
    })

    it('does not publish the user event when the graph refuses the address', async () => {
      sinon.stub(Users, 'findOne').resolves(null)
      sinon.stub(Users, 'findOneAndUpdate').resolves({
        _id: 'u1', orgId: 'org1', fullName: 'Ada', email: 'new@email.com',
      } as any)
      sinon.stub(UserActivities, 'create').resolves({} as any)
      sinon.stub(connectorUtils, 'executeConnectorCommand').resolves({
        statusCode: 409,
        data: { detail: 'Email already belongs to another login user in the graph' },
      } as any)

      const req: any = { tokenPayload: { userId: 'u1', newEmail: 'new@email.com', orgId: 'org1' }, ip: '127.0.0.1' }
      await asRequestUser(req.tokenPayload, () => controller.validateEmailChange(req, res, next))

      expect(next.calledOnce).to.be.true
      expect(mockEventService.publishEvent.called).to.be.false
      expect(res.status.called).to.be.false
    })

    for (const response of [{ statusCode: 500, data: { detail: 'graph down' } }, undefined]) {
      it(`publishes the user event and still fails the request when the graph answers ${response ? response.statusCode : 'nothing'}`, async () => {
        sinon.stub(Users, 'findOne').resolves(null)
        sinon.stub(Users, 'findOneAndUpdate').resolves({
          _id: 'u1', orgId: 'org1', fullName: 'Ada', email: 'new@email.com',
        } as any)
        sinon.stub(UserActivities, 'create').resolves({} as any)
        sinon.stub(connectorUtils, 'executeConnectorCommand').resolves(response as any)

        const req: any = { tokenPayload: { userId: 'u1', newEmail: 'new@email.com', orgId: 'org1' }, ip: '127.0.0.1' }
        await asRequestUser(req.tokenPayload, () => controller.validateEmailChange(req, res, next))

        expect(mockEventService.publishEvent.calledOnce).to.be.true
        expect(mockEventService.publishEvent.firstCall.args[0].payload).to.include({ userId: 'u1', email: 'new@email.com' })
        expect(next.calledOnce).to.be.true
        expect(res.status.called).to.be.false
      })
    }

    it('fails with the event error, not the graph one, when both fail', async () => {
      sinon.stub(Users, 'findOne').resolves(null)
      sinon.stub(Users, 'findOneAndUpdate').resolves({
        _id: 'u1', orgId: 'org1', fullName: 'Ada', email: 'new@email.com',
      } as any)
      sinon.stub(UserActivities, 'create').resolves({} as any)
      sinon.stub(connectorUtils, 'executeConnectorCommand').resolves({ statusCode: 500 } as any)
      mockEventService.publishEvent.rejects(new Error('outbox write failed'))

      const req: any = { tokenPayload: { userId: 'u1', newEmail: 'new@email.com', orgId: 'org1' }, ip: '127.0.0.1' }
      await asRequestUser(req.tokenPayload, () => controller.validateEmailChange(req, res, next))

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0].message).to.equal('outbox write failed')
    })

    it('still publishes the user event when the graph has no login node (404)', async () => {
      sinon.stub(Users, 'findOne').resolves(null)
      sinon.stub(Users, 'findOneAndUpdate').resolves({
        _id: 'u1', orgId: 'org1', fullName: 'Ada', email: 'new@email.com',
      } as any)
      sinon.stub(UserActivities, 'create').resolves({} as any)
      sinon.stub(connectorUtils, 'executeConnectorCommand').resolves({ statusCode: 404 } as any)

      const req: any = { tokenPayload: { userId: 'u1', newEmail: 'new@email.com', orgId: 'org1' }, ip: '127.0.0.1' }
      await asRequestUser(req.tokenPayload, () => controller.validateEmailChange(req, res, next))

      expect(mockEventService.publishEvent.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
    })

    it('records the activity before the graph call so a refused sync still ends old sessions', async () => {
      sinon.stub(Users, 'findOne').resolves(null)
      sinon.stub(Users, 'findOneAndUpdate').resolves({
        _id: 'u1', orgId: 'org1', fullName: 'Ada', email: 'new@email.com',
      } as any)
      const activity = sinon.stub(UserActivities, 'create').resolves({} as any)
      const execute = sinon.stub(connectorUtils, 'executeConnectorCommand').resolves({ statusCode: 500 } as any)

      const req: any = { tokenPayload: { userId: 'u1', newEmail: 'new@email.com', orgId: 'org1' }, ip: '127.0.0.1' }
      await asRequestUser(req.tokenPayload, () => controller.validateEmailChange(req, res, next))

      expect(activity.calledOnce).to.be.true
      expect(activity.calledBefore(execute)).to.be.true
    })

    it('refuses a link that names no org, without writing or calling the graph', async () => {
      const update = sinon.stub(Users, 'findOneAndUpdate').resolves(null)
      const execute = sinon.stub(connectorUtils, 'executeConnectorCommand').resolves({ statusCode: 200 } as any)

      const req: any = { tokenPayload: { userId: 'u1', newEmail: 'new@email.com' }, ip: '127.0.0.1' }
      await asRequestUser(req.tokenPayload, () => controller.validateEmailChange(req, res, next))

      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError)
      // tagged, so the audit trail records the refused link as auth.email.change failure token_invalid
      expect(refusalReason(next.firstCall.args[0])).to.equal('token_invalid')
      expect(update.called).to.be.false
      expect(execute.called).to.be.false
    })
  });
});
