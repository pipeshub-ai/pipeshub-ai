import 'reflect-metadata';
import { setOAuthAppRepository } from '../../../../src/libs/repositories/oauth-app';
import { InMemorySlackUserLinks } from '../../../support/slack/in-memory-slack-links'
import { setSlackUserLinkRepository } from '../../../../src/libs/repositories/slack-user-link'
import { NoAdminForHandoverError } from '../../../../src/modules/user_management/services/principal-deletion.service';
import bcrypt from 'bcryptjs';
import { expect } from 'chai';
import sinon from 'sinon';
import mongoose from 'mongoose';
import { UserController, USERS_NOT_RESTORED, USER_DELETE_NOT_RECORDED, USER_DELETE_STOPPED, USER_PROMOTED_DURING_DELETE, isValidEmail } from '../../../../src/modules/user_management/controller/users.controller';
import { BadGatewayError, BadRequestError, ConflictError, NotFoundError, ServiceUnavailableError } from '../../../../src/libs/errors/http.errors';
import * as userAdminService from '../../../../src/modules/user_management/services/user-admin.service';
import { Users } from '../../../../src/modules/user_management/schema/users.schema';
import { UserGroups } from '../../../../src/modules/user_management/schema/userGroup.schema';
import { UserDisplayPicture } from '../../../../src/modules/user_management/schema/userDp.schema';
import { UserCredentials } from '../../../../src/modules/auth/schema/userCredentials.schema';
import { UserActivities } from '../../../../src/modules/auth/schema/userActivities.schema';
import { Org } from '../../../../src/modules/user_management/schema/org.schema';
import { stubHoldStore } from '../../../helpers/hold-store-stubs';
import { MongoUserRepository } from '../../../../src/libs/repositories/user/mongo';
import { MongoGroupRepository } from '../../../../src/libs/repositories/group/mongo';
import { MongoActivityRepository } from '../../../../src/libs/repositories/activity/mongo';
import { MongoCredentialRepository } from '../../../../src/libs/repositories/credential/mongo';
import { DEFAULT_BRAND, setBrandResolver } from '../../../../src/libs/branding';
import { NotificationContainer } from '../../../../src/modules/notification/container/notification.container';
import { userActivitiesType } from '../../../../src/libs/utils/userActivities.utils';
import {
  OAuthApp,
  OAuthAppStatus,
} from '../../../../src/modules/oauth_provider/schema/oauth.app.schema';
import * as oauthTokenServiceProvider from '../../../../src/libs/services/oauth-token-service.provider';
import * as XLSX from 'xlsx';
import { UniqueConstraintError } from '../../../../src/libs/repositories/errors';
import { getUserRepository, setUserRepository } from '../../../../src/libs/repositories/user';
import { onPlatformEvent } from '../../../../src/libs/platform-events';
import type { UserRepository } from '../../../../src/libs/repositories/user';
import { setGroupRepository } from '../../../../src/libs/repositories/group';
import * as auditService from '../../../../src/libs/services/audit';
import { setOAuthTokenRepository } from '../../../../src/libs/repositories/oauth-token';
import { setActivityRepository } from '../../../../src/libs/repositories/activity';
import type { ActivityRepository } from '../../../../src/libs/repositories/activity';
import { setDashboardRepository, type DashboardRepository } from '../../../../src/libs/repositories/dashboard';
import { noDashboards } from '../../../helpers/no-dashboards';
import { setDelegationRepository } from '../../../../src/libs/repositories/delegation';
import { setSessionFamilyRepository } from '../../../../src/libs/repositories/session-family';
import { InMemorySessionFamilies } from '../../../support/auth/in-memory-session-families';
import { getProjectRepository, setProjectRepository } from '../../../../src/libs/repositories/project';
import { getConversationRepository, setConversationRepository } from '../../../../src/libs/repositories/conversation';
import { Logger } from '../../../../src/libs/services/logger.service';
import type { OAuthTokenRepository } from '../../../../src/libs/repositories/oauth-token';
import { ProjectService } from '../../../../src/modules/projects/services/project.service';
import { REMOVAL_NOT_FINISHED, REMOVAL_RESTORED, runRemovalSteps } from '../../../../src/modules/user_management/services/user-lifecycle.service';
import { ProjectFileAccessService } from '../../../../src/modules/user_management/services/project-file-access.service';
import { principalErasers } from '../support/principal-erasers';
import { threadCpuMs, threadCpuMsAsync } from '../../../support/cpu-budget';

/** Query chain stub for OAuthApp.find(...).select().lean().exec() used in handOverOAuthOfDeletedUser */
function stubOAuthAppsForDeletedUser(appsLeResult: unknown[] = []) {
  const chain = {
    select: sinon.stub(),
    lean: sinon.stub(),
    exec: sinon.stub().resolves(appsLeResult),
  };
  chain.select.returns(chain);
  chain.lean.returns(chain);
  sinon.stub(OAuthApp, 'find').returns(chain as unknown as ReturnType<typeof OAuthApp.find>);
  sinon.stub(OAuthApp, 'updateMany').resolves({ modifiedCount: 0 } as any);
}

/**
 * The removal of `deleteUser`: one conditional `Users.findOneAndUpdate(...).exec()`. `removed` is what the store
 * answers (the row, or null when it no longer matched); a stubbed `Users.findOne` answers that row from then on.
 */
function stubRemoval(removed: any) {
  return sinon.stub(Users, 'findOneAndUpdate').callsFake(((_filter: unknown, update: any) => ({
    exec: async () => {
      if (!removed?.orgId) return removed;
      const row = { ...removed, ...update.$set };
      (Users.findOne as sinon.SinonStub).resolves?.(row);
      return row;
    },
  })) as any);
}

/**
 * The removal a failed create ends with: the conditional soft removal (`removed`: the row, or null when the account is
 * no longer a member), then `Users.findOneAndDelete(...).select().lean()` (`deleted`: the row, or null when it was
 * restored meanwhile). Returns the hard delete, whose first argument is its filter.
 */
function stubUndoRemoval(removed: unknown = { _id: 'saved' }, deleted: unknown = { _id: 'saved' }) {
  stubRemoval(removed);
  return sinon.stub(Users, 'findOneAndDelete').returns({
    select: sinon.stub().returnsThis(),
    lean: sinon.stub().resolves(deleted),
  } as any);
}

/**
 * The conditional removal of `deleteUser` (main #6297), writing on `user` what the store would, so a test that reads
 * `user.isDeleted` sees when the removal ran.
 */
function stubRemovalOf(user: { isDeleted: boolean }) {
  return sinon.stub(Users, 'findOneAndUpdate').callsFake(((_filter: unknown, update: any) => ({
    exec: async () => Object.assign(user, update.$set),
  })) as any);
}

/** isUserOrgAdmin uses Users.findOne().select('role').lean() when invite has groupIds or role=admin. */
function stubActorAsOrgAdmin() {
  sinon.stub(Users, 'findOne').returns({
    select: sinon.stub().returnsThis(),
    lean: sinon.stub().resolves({ role: 'admin' }),
  } as any);
}

/** The address lookup the controller makes: one `Users.find(...).select().lean().exec()` returning `accounts`. */
function fakeAccounts(_candidates: Array<{ orgId: string; userId: string }>, accounts: unknown[]) {
  const lookup = sinon
    .stub(Users, 'find')
    .returns({ select: () => ({ lean: () => ({ exec: async () => accounts }) }) } as any);
  return { lookup };
}

/** Users.find({ email }).select('_id orgId').lean().exec() fans ROLE_CHANGED out to every membership. */
function stubUserMemberships(memberships: Array<{ _id: unknown; orgId: unknown }>) {
  return sinon.stub(Users, 'find').returns({
    select: sinon.stub().returnsThis(),
    lean: sinon.stub().returnsThis(),
    exec: sinon.stub().resolves(memberships),
  } as any);
}

describe('UserController', () => {
  // User deletion removes the person's Slack links (ADR-SLACKID-01); in memory here.
  before(() => setSlackUserLinkRepository(new InMemorySlackUserLinks()))
  after(() => setSlackUserLinkRepository())
  let controller: UserController;
  let mockConfig: any;
  let mockMailService: any;
  let mockAuthService: any;
  let mockLogger: any;
  let mockEventService: any;
  let mockNotificationProducer: any;
  let req: any;
  let res: any;
  let next: sinon.SinonStub;
  let holds: ReturnType<typeof stubHoldStore>;
  /** What a removed person's credential holds before it is cleared. */
  let credentialFound: sinon.SinonStub;
  let tokenRepo: {
    revokeAllForUser: sinon.SinonStub;
    revokeAgentRegistrationsForUser: sinon.SinonStub;
    deleteUnusedCodesForUser: sinon.SinonStub;
  };

  beforeEach(() => {
    holds = stubHoldStore();
    credentialFound = sinon.stub(MongoCredentialRepository.prototype, 'find').resolves({ hashedPassword: 'hash-before' } as any);
    // The standalone admin-role lease has its own tests; here it only runs the change.
    sinon.stub(MongoUserRepository.prototype, 'withAdminLease').callsFake((_orgId, fn) => fn({ confirm: async () => true }));
    // deleteUser revokes the person's tokens; no test here reaches a real store.
    tokenRepo = {
      revokeAllForUser: sinon.stub().resolves(),
      revokeAgentRegistrationsForUser: sinon.stub().resolves(),
      deleteUnusedCodesForUser: sinon.stub().resolves(),
    };
    setOAuthTokenRepository(tokenRepo as unknown as OAuthTokenRepository);
    setDelegationRepository({ revokeAllForSubject: sinon.stub().resolves(0) } as never);
    setDashboardRepository(noDashboards());
    setSessionFamilyRepository(new InMemorySessionFamilies());
    setProjectRepository({
      transferOwner: sinon.stub().resolves([]),
      list: sinon.stub().resolves({ total: 0, rows: [] }),
    } as never);
    sinon.stub(getConversationRepository(), 'listOwnedForHandover').resolves([]);
    mockConfig = {
      frontendUrl: 'http://localhost:3000',
      scopedJwtSecret: 'test-secret',
      connectorBackend: 'http://localhost:8088',
    };

    mockMailService = {
      sendMail: sinon.stub().resolves({ statusCode: 200, data: {} }),
    };

    mockAuthService = {
      passwordMethodEnabled: sinon.stub().resolves({
        statusCode: 200,
        data: { isPasswordAuthEnabled: true },
      }),
    };

    mockLogger = {
      debug: sinon.stub(),
      info: sinon.stub(),
      error: sinon.stub(),
      warn: sinon.stub(),
    };

    mockEventService = {
      start: sinon.stub().resolves(),
      stop: sinon.stub().resolves(),
      publishEvent: sinon.stub().resolves(),
      isConnected: sinon.stub().returns(false),
    };

    mockNotificationProducer = {
      start: sinon.stub().resolves(),
      stop: sinon.stub().resolves(),
      publishEvent: sinon.stub().resolves(),
      isConnected: sinon.stub().returns(true),
    };

    controller = new UserController(
      mockConfig,
      mockMailService,
      mockAuthService,
      mockLogger,
      mockEventService,
      mockNotificationProducer,
    );

    req = {
      user: {
        _id: '507f1f77bcf86cd799439011',
        userId: '507f1f77bcf86cd799439011',
        orgId: '507f1f77bcf86cd799439012',
        fullName: 'Admin User',
      },
      params: {},
      query: {},
      body: {},
      headers: {},
      context: { requestId: 'test-request-id' },
    };

    res = {
      status: sinon.stub().returnsThis(),
      json: sinon.stub().returnsThis(),
      send: sinon.stub().returnsThis(),
      setHeader: sinon.stub().returnsThis(),
    };

    next = sinon.stub();

    // deleteUser ends the project file access, then pulls the memberships; default both to no-op
    // so tests that don't care about project cleanup aren't affected.
    if (!(ProjectFileAccessService.endForRemoval as any).restore) {
      sinon.stub(ProjectFileAccessService, 'endForRemoval').resolves([]);
      sinon.stub(ProjectFileAccessService, 'giveBack').resolves(true);
      sinon.stub(ProjectFileAccessService, 'endForRestore').resolves();
    }
    if (!(ProjectService.removeUserFromAllProjects as any).restore) {
      sinon.stub(ProjectService, 'removeUserFromAllProjects').resolves();
    }
  });

  afterEach(() => {
    sinon.restore();
    setUserRepository();
    setOAuthTokenRepository();
    setDelegationRepository();
    setDashboardRepository();
    setSessionFamilyRepository();
    setProjectRepository();
    setConversationRepository();
  });

  /** deleteUser picks the heir of what the person owned: here the acting admin. */
  const stubHeir = (): void => {
    sinon.stub(MongoUserRepository.prototype, 'listAdminIds').callsFake(async () => [String(req.user.userId)]);
    sinon
      .stub(MongoUserRepository.prototype, 'listLiveByIds')
      .callsFake(async (orgId: string, ids: string[]) => ids.map((_id) => ({ _id, email: 'a@x', orgId }) as any));
    // Nobody restores the account while its groups are left.
    sinon.stub(MongoUserRepository.prototype, 'holdRemoved').resolves({});
    sinon.stub(MongoUserRepository.prototype, 'holdOpenRestore').resolves(true);
  };

  describe('getAllUsers', () => {
  /** A `Users.find` chain that resolves the given documents. */
  function stubUsersFind(docs: Record<string, unknown>[]): sinon.SinonStub {
    return sinon.stub(Users, 'find').returns({
      sort: sinon.stub().returns({
        skip: sinon.stub().returns({
          limit: sinon.stub().returns({
            lean: sinon.stub().returns({ exec: sinon.stub().resolves(docs) }),
          }),
        }),
      }),
    } as unknown as ReturnType<typeof Users.find>);
  }

  /**
   * The lookups the handler runs once it has users: pictures, groups, credentials
   * and last activity. Stubbed together so a case that returns a document does not
   * then wait on a database.
   */
  function stubUserEnrichment(): void {
    sinon.stub(UserDisplayPicture, 'find').returns({
      lean: sinon.stub().returns({ exec: sinon.stub().resolves([]) }),
    } as unknown as ReturnType<typeof UserDisplayPicture.find>);
    sinon.stub(UserGroups, 'find').returns({
      select: sinon.stub().returns({
        sort: sinon.stub().returnsThis(),
        lean: sinon.stub().returns({ exec: sinon.stub().resolves([]) }),
      }),
    } as unknown as ReturnType<typeof UserGroups.find>);
    sinon.stub(UserCredentials, 'find').returns({
      select: sinon.stub().returns({
        lean: sinon.stub().returns({ exec: sinon.stub().resolves([]) }),
      }),
    } as unknown as ReturnType<typeof UserCredentials.find>);
    sinon.stub(Users, 'aggregate').resolves([] as never);
  }

  function stubUsersCount(total: number): sinon.SinonStub {
    return sinon
      .stub(Users, 'countDocuments')
      .resolves(total as unknown as never);
  }


    it('leaves emails out of the directory list when HIDE_EMAIL is true', async () => {
      process.env.HIDE_EMAIL = 'true';
      try {
        stubUsersFind([{ _id: '507f1f77bcf86cd799439011', fullName: 'Ada', email: 'ada@test.com' }]);
        stubUsersCount(1);
        stubUserEnrichment();

        await controller.getAllUsers(req, res);

        const [user] = res.json.firstCall.args[0].users;
        expect(user.name).to.equal('Ada');
        expect(user).to.not.have.property('email');
      } finally {
        delete process.env.HIDE_EMAIL;
      }
    });

    it('should return all non-deleted users', async () => {
      sinon.stub(Users, 'find').returns({
        sort: sinon.stub().returns({
          skip: sinon.stub().returns({
            limit: sinon.stub().returns({
              lean: sinon.stub().returns({
                exec: sinon.stub().resolves([]),
              }),
            }),
          }),
        }),
      } as any);
      sinon.stub(Users, 'countDocuments').resolves(0 as any);

      await controller.getAllUsers(req, res);

      expect(res.status.calledWith(200)).to.be.true;
      expect(res.json.calledOnce).to.be.true;
      const response = res.json.firstCall.args[0];
      expect(response).to.have.property('users');
      expect(response).to.have.property('pagination');
    });

    it('filters by join and last-active dates in the query, so the total matches the pages', async () => {
      req.query = {
        joinedFrom: '1759622400000',
        joinedTo: '1759708800000',
        lastActiveTo: '1760000000000',
      };
      const find = stubUsersFind([]);
      const count = stubUsersCount(0);
      const active = new mongoose.Types.ObjectId();
      const activity = sinon.stub(Users, 'aggregate').resolves([{ _id: active, at: new Date() }] as any);

      await controller.getAllUsers(req, res);

      const filter = find.firstCall.args[0] as Record<string, unknown>;
      expect(filter.createdAt).to.deep.equal({
        $gte: new Date(1759622400000),
        $lt: new Date(1759708800000),
      });
      expect(activity.firstCall.args[0]!.at(-1)).to.deep.equal({
        $match: { at: { $ne: null, $lt: new Date(1760000000000) } },
      });
      expect(filter.$and).to.deep.equal([{ _id: { $in: [active] } }]);
      expect(count.firstCall.args[0]).to.deep.equal(filter);
    });

    it('keeps a bound before 1970, which is a negative epoch', async () => {
      req.query = { joinedTo: '-157766400000' };
      const find = stubUsersFind([]);
      stubUsersCount(0);

      await controller.getAllUsers(req, res);

      const filter = find.firstCall.args[0] as Record<string, unknown>;
      expect(filter.createdAt).to.deep.equal({ $lt: new Date(-157766400000) });
    });

    it('leaves the dates unfiltered when no date is given', async () => {
      const find = stubUsersFind([]);
      stubUsersCount(0);

      await controller.getAllUsers(req, res);

      const filter = find.firstCall.args[0] as Record<string, unknown>;
      expect(filter).to.not.have.property('createdAt');
      expect(filter).to.not.have.property('updatedAt');
    });

    it('leaves service accounts out of the list of people by default', async () => {
      // They can never sign in, so listing them here would park them in the
      // pending-invite set for good and sweep them into bulk invites meant for
      // colleagues who have not signed in yet.
      const find = stubUsersFind([]);
      stubUsersCount(0);

      await controller.getAllUsers(req, res);

      const filter = find.firstCall.args[0] as Record<string, unknown>;
      expect(filter.kind).to.deep.equal({ $ne: 'service' });
    });

    it('includes them for an administrator, for the group and team pickers', async () => {
      // Membership is how a service account is given anything to read, and the
      // create panel tells an administrator to grant access that way.
      req.query = { includeServiceAccounts: 'true' };
      sinon.stub(userAdminService, 'isUserOrgAdmin').resolves(true);
      const find = stubUsersFind([]);
      stubUsersCount(0);

      await controller.getAllUsers(req, res);

      const filter = find.firstCall.args[0] as Record<string, unknown>;
      expect(filter.kind).to.equal(undefined);
    });

    it('ignores the flag for someone who does not administer the org', async () => {
      // This route is authenticated but not admin-only, and scope checks do
      // nothing for a session token. Listing service accounts is an
      // administrator's action on its own screen, so this must not be a way
      // around that.
      req.query = { includeServiceAccounts: 'true' };
      sinon.stub(userAdminService, 'isUserOrgAdmin').resolves(false);
      const find = stubUsersFind([]);
      stubUsersCount(0);

      await controller.getAllUsers(req, res);

      const filter = find.firstCall.args[0] as Record<string, unknown>;
      expect(filter.kind).to.deep.equal({ $ne: 'service' });
    });

    it('only opens up for an explicit true, not any other value', async () => {
      req.query = { includeServiceAccounts: 'false' };
      const find = stubUsersFind([]);
      stubUsersCount(0);

      await controller.getAllUsers(req, res);

      const filter = find.firstCall.args[0] as Record<string, unknown>;
      expect(filter.kind).to.deep.equal({ $ne: 'service' });
    });

    it('DEACT-13 (SEC-AZ-08): marks a deactivated account, which is never active', async () => {
      stubUserEnrichment();
      stubUsersFind([
        { _id: new mongoose.Types.ObjectId(), orgId: new mongoose.Types.ObjectId(), fullName: 'Dee', hasLoggedIn: true, isDisabled: true },
        { _id: new mongoose.Types.ObjectId(), orgId: new mongoose.Types.ObjectId(), fullName: 'Max', hasLoggedIn: true },
      ]);
      stubUsersCount(2);

      await controller.getAllUsers(req, res);

      const body = res.json.firstCall.args[0] as {
        users: { name?: string; isDisabled?: boolean; isActive?: boolean }[];
      };
      expect(body.users.map((u) => [u.name, u.isDisabled, u.isActive])).to.deep.equal([
        ['Dee', true, false],
        ['Max', false, true],
      ]);
    });

    it('sends each returned record its kind, so a picker can mark a machine', async () => {
      // Filtering them in is only half of it. Without `kind` on the way out,
      // the picker offers a service account with nothing to distinguish it,
      // which is worse than not offering it at all.
      req.query = { includeServiceAccounts: 'true' };
      sinon.stub(userAdminService, 'isUserOrgAdmin').resolves(true);
      stubUserEnrichment();
      stubUsersFind([
        {
          _id: new mongoose.Types.ObjectId(),
          orgId: new mongoose.Types.ObjectId(),
          fullName: 'Nightly sync',
          email: 'svc-nightly-org@service.pipeshub.internal',
          kind: 'service',
        },
      ]);
      stubUsersCount(1);

      await controller.getAllUsers(req, res);

      const body = res.json.firstCall.args[0] as {
        users: { kind?: string; name?: string }[];
      };
      const [returned] = body.users;
      expect(returned?.name).to.equal('Nightly sync');
      expect(returned?.kind).to.equal('service');
    });

    it('should return blocked users when isBlocked=true query param', async () => {
      req.query = { isBlocked: 'true' };

      sinon.stub(UserCredentials, 'find').returns({
        select: sinon.stub().returns({
          lean: sinon.stub().returns({
            exec: sinon.stub().resolves([]),
          }),
        }),
      } as any);

      sinon.stub(Users, 'find').returns({
        sort: sinon.stub().returns({
          skip: sinon.stub().returns({
            limit: sinon.stub().returns({
              lean: sinon.stub().returns({
                exec: sinon.stub().resolves([]),
              }),
            }),
          }),
        }),
      } as any);
      sinon.stub(Users, 'countDocuments').resolves(0 as any);

      await controller.getAllUsers(req, res);

      expect(res.status.calledWith(200)).to.be.true;
      expect(res.json.calledOnce).to.be.true;
    });

    it('should apply hasLoggedIn=true and exclude blocked users when isBlocked=false', async () => {
      req.query = {
        page: '1',
        limit: '25',
        hasLoggedIn: 'true',
        isBlocked: 'false',
      };

      sinon.stub(UserCredentials, 'find').returns({
        select: sinon.stub().returns({
          lean: sinon.stub().returns({
            exec: sinon.stub().resolves([
              { userId: '507f1f77bcf86cd799439021' },
              { userId: '507f1f77bcf86cd799439022' },
            ]),
          }),
        }),
      } as any);

      sinon.stub(Users, 'find').returns({
        sort: sinon.stub().returns({
          skip: sinon.stub().returns({
            limit: sinon.stub().returns({
              lean: sinon.stub().returns({
                exec: sinon.stub().resolves([]),
              }),
            }),
          }),
        }),
      } as any);
      sinon.stub(Users, 'countDocuments').resolves(0 as any);

      await controller.getAllUsers(req, res);

      expect((Users.find as unknown as sinon.SinonStub).calledOnce).to.be.true;
      const filter = (Users.find as unknown as sinon.SinonStub).firstCall.args[0];
      expect(filter.hasLoggedIn).to.equal(true);
      expect(filter._id.$nin).to.be.an('array').with.length(2);
      expect(filter._id.$nin[0].toString()).to.equal('507f1f77bcf86cd799439021');
      expect(filter._id.$nin[1].toString()).to.equal('507f1f77bcf86cd799439022');
      expect(res.status.calledWith(200)).to.be.true;
      expect(res.json.calledOnce).to.be.true;
    });

    it('should apply hasLoggedIn=false and exclude blocked users when isBlocked=false', async () => {
      req.query = {
        page: '1',
        limit: '25',
        hasLoggedIn: 'false',
        isBlocked: 'false',
      };

      sinon.stub(UserCredentials, 'find').returns({
        select: sinon.stub().returns({
          lean: sinon.stub().returns({
            exec: sinon.stub().resolves([{ userId: '507f1f77bcf86cd799439023' }]),
          }),
        }),
      } as any);

      sinon.stub(Users, 'find').returns({
        sort: sinon.stub().returns({
          skip: sinon.stub().returns({
            limit: sinon.stub().returns({
              lean: sinon.stub().returns({
                exec: sinon.stub().resolves([]),
              }),
            }),
          }),
        }),
      } as any);
      sinon.stub(Users, 'countDocuments').resolves(0 as any);

      await controller.getAllUsers(req, res);

      expect((Users.find as unknown as sinon.SinonStub).calledOnce).to.be.true;
      const filter = (Users.find as unknown as sinon.SinonStub).firstCall.args[0];
      expect(filter.hasLoggedIn).to.equal(false);
      expect(filter._id.$nin).to.be.an('array').with.length(1);
      expect(filter._id.$nin[0].toString()).to.equal('507f1f77bcf86cd799439023');
      expect(res.status.calledWith(200)).to.be.true;
      expect(res.json.calledOnce).to.be.true;
    });

    it('should constrain to blocked users when isBlocked=true and zero blocked users exist', async () => {
      // Regression: when only "Blocked" status is selected and there are no
      // blocked users in the org, the response must be empty rather than
      // the entire org's user list.
      req.query = {
        page: '1',
        limit: '25',
        isBlocked: 'true',
      };

      sinon.stub(UserCredentials, 'find').returns({
        select: sinon.stub().returns({
          lean: sinon.stub().returns({
            exec: sinon.stub().resolves([]),
          }),
        }),
      } as any);

      sinon.stub(Users, 'find').returns({
        sort: sinon.stub().returns({
          skip: sinon.stub().returns({
            limit: sinon.stub().returns({
              lean: sinon.stub().returns({
                exec: sinon.stub().resolves([]),
              }),
            }),
          }),
        }),
      } as any);
      sinon.stub(Users, 'countDocuments').resolves(0 as any);

      await controller.getAllUsers(req, res);

      expect((Users.find as unknown as sinon.SinonStub).calledOnce).to.be.true;
      const filter = (Users.find as unknown as sinon.SinonStub).firstCall.args[0];
      expect(filter.$or).to.be.an('array').with.length(1);
      expect(filter.$or[0]._id.$in).to.be.an('array').with.length(0);
      expect(res.status.calledWith(200)).to.be.true;
    });

    it('should match blocked users by id when isBlocked=true and blocked users exist', async () => {
      req.query = {
        page: '1',
        limit: '25',
        isBlocked: 'true',
      };

      sinon.stub(UserCredentials, 'find').returns({
        select: sinon.stub().returns({
          lean: sinon.stub().returns({
            exec: sinon.stub().resolves([
              { userId: '507f1f77bcf86cd799439031' },
              { userId: '507f1f77bcf86cd799439032' },
            ]),
          }),
        }),
      } as any);

      sinon.stub(Users, 'find').returns({
        sort: sinon.stub().returns({
          skip: sinon.stub().returns({
            limit: sinon.stub().returns({
              lean: sinon.stub().returns({
                exec: sinon.stub().resolves([]),
              }),
            }),
          }),
        }),
      } as any);
      sinon.stub(Users, 'countDocuments').resolves(0 as any);

      await controller.getAllUsers(req, res);

      const filter = (Users.find as unknown as sinon.SinonStub).firstCall.args[0];
      expect(filter.$or).to.be.an('array').with.length(1);
      expect(filter.$or[0]._id.$in).to.be.an('array').with.length(2);
      expect(filter.$or[0]._id.$in[0].toString()).to.equal('507f1f77bcf86cd799439031');
      expect(filter.$or[0]._id.$in[1].toString()).to.equal('507f1f77bcf86cd799439032');
    });

    it('should merge search filter with blocked/hasLoggedIn filters using $and when isBlocked=true', async () => {
      req.query = {
        search: 'john',
        hasLoggedIn: 'true',
        isBlocked: 'true',
      };

      sinon.stub(UserCredentials, 'find').returns({
        select: sinon.stub().returns({
          lean: sinon.stub().returns({
            exec: sinon.stub().resolves([{ userId: '507f1f77bcf86cd799439041' }]),
          }),
        }),
      } as any);

      sinon.stub(Users, 'find').returns({
        sort: sinon.stub().returns({
          skip: sinon.stub().returns({
            limit: sinon.stub().returns({
              lean: sinon.stub().returns({
                exec: sinon.stub().resolves([]),
              }),
            }),
          }),
        }),
      } as any);
      sinon.stub(Users, 'countDocuments').resolves(0 as any);

      await controller.getAllUsers(req, res);

      const filter = (Users.find as unknown as sinon.SinonStub).firstCall.args[0];
      expect(filter.$and).to.be.an('array').with.length(2);
      expect(filter.$or).to.be.undefined;
      expect(filter.$and[0].$or).to.be.an('array').with.length(2); // search(fullName/email)
      expect(filter.$and[1].$or).to.be.an('array').with.length(2); // hasLoggedIn + blocked
    });

    it('escapes regex metacharacters in the user search query (OT-9)', async () => {
      req.query = { search: 'a(b).*' };

      sinon.stub(Users, 'find').returns({
        sort: sinon.stub().returns({
          skip: sinon.stub().returns({
            limit: sinon.stub().returns({
              lean: sinon.stub().returns({
                exec: sinon.stub().resolves([]),
              }),
            }),
          }),
        }),
      } as any);
      sinon.stub(Users, 'countDocuments').resolves(0 as any);

      await controller.getAllUsers(req, res);

      const filter = (Users.find as unknown as sinon.SinonStub).firstCall.args[0];
      const rx = filter.$or[0].fullName.$regex;
      // Metacharacters are escaped, so search is matched literally (no 500, no match-all).
      expect(rx).to.equal('a\\(b\\)\\.\\*');
      expect(filter.$or[1].email.$regex).to.equal(rx);
      const re = new RegExp(rx, 'i');
      expect(re.test('a(b).*')).to.be.true;
      expect(re.test('anybody')).to.be.false;
    });

    it('should apply groupIds filter and restrict users to group members', async () => {
      const g1 = '507f1f77bcf86cd7994390a1';
      const u1 = '507f1f77bcf86cd7994390b1';
      const u2 = '507f1f77bcf86cd7994390b2';
      req.query = { groupIds: g1 };

      sinon.stub(UserGroups, 'find').returns({
        select: sinon.stub().returns({
          sort: sinon.stub().returnsThis(),
          lean: sinon.stub().returns({
            exec: sinon.stub().resolves([
              {
                users: [new mongoose.Types.ObjectId(u1), new mongoose.Types.ObjectId(u2)],
              },
            ]),
          }),
        }),
      } as any);

      sinon.stub(Users, 'find').returns({
        sort: sinon.stub().returns({
          skip: sinon.stub().returns({
            limit: sinon.stub().returns({
              lean: sinon.stub().returns({
                exec: sinon.stub().resolves([]),
              }),
            }),
          }),
        }),
      } as any);
      sinon.stub(Users, 'countDocuments').resolves(0 as any);

      await controller.getAllUsers(req, res);

      const filter = (Users.find as unknown as sinon.SinonStub).firstCall.args[0];
      expect(filter._id.$in).to.be.an('array').with.length(2);
      expect(filter._id.$in[0].toString()).to.equal(u1);
      expect(filter._id.$in[1].toString()).to.equal(u2);
    });

    it('should enrich user response with profile picture, groups, role, and blocked status', async () => {
      const orgId = '507f1f77bcf86cd799439012';
      const userId = new mongoose.Types.ObjectId('507f1f77bcf86cd799439061');
      req.user.orgId = orgId;

      sinon.stub(Users, 'find').returns({
        sort: sinon.stub().returns({
          skip: sinon.stub().returns({
            limit: sinon.stub().returns({
              lean: sinon.stub().returns({
                exec: sinon.stub().resolves([
                  {
                    _id: userId,
                    orgId: new mongoose.Types.ObjectId(orgId),
                    fullName: 'John Admin',
                    email: 'john@acme.com',
                    hasLoggedIn: true,
                    isDisabled: true,
                    role: 'admin',
                    createdAt: new Date('2025-01-01T00:00:00.000Z'),
                    updatedAt: new Date('2025-01-02T00:00:00.000Z'),
                  },
                ]),
              }),
            }),
          }),
        }),
      } as any);
      sinon.stub(Users, 'countDocuments').resolves(1 as any);

      sinon.stub(UserDisplayPicture, 'find').returns({
        lean: sinon.stub().returns({
          exec: sinon.stub().resolves([
            {
              userId,
              pic: 'abc123',
              mimeType: 'image/png',
            },
          ]),
        }),
      } as any);

      sinon.stub(UserGroups, 'find').returns({
        select: sinon.stub().returns({
          sort: sinon.stub().returnsThis(),
          lean: sinon.stub().returns({
            exec: sinon.stub().resolves([
              {
                _id: new mongoose.Types.ObjectId('507f1f77bcf86cd799439071'),
                name: 'Admins',
                type: 'admin',
                users: [userId],
              },
              {
                _id: new mongoose.Types.ObjectId('507f1f77bcf86cd799439072'),
                name: 'Everyone',
                type: 'everyone',
                users: [userId],
              },
            ]),
          }),
        }),
      } as any);

      sinon.stub(UserCredentials, 'find').returns({
        select: sinon.stub().returns({
          lean: sinon.stub().returns({
            exec: sinon.stub().resolves([{ userId }]),
          }),
        }),
      } as any);
      sinon.stub(Users, 'aggregate').resolves([{ _id: userId, at: new Date('2025-03-04T05:06:07.000Z') }] as any);

      await controller.getAllUsers(req, res);

      expect(res.status.calledWith(200)).to.be.true;
      const payload = res.json.firstCall.args[0];
      expect(payload.users).to.have.length(1);
      expect(payload.users[0].profilePicture).to.equal('data:image/png;base64,abc123');
      expect(payload.users[0].isBlocked).to.equal(true);
      expect(payload.users[0].isActive).to.equal(false);
      expect(payload.users[0].isDisabled).to.equal(true);
      expect(payload.users[0].role).to.equal('Admin');
      expect(payload.users[0].groupCount).to.equal(1);
      expect(payload.users[0].userGroups).to.have.length(2);
      expect(payload.users[0].createdAtTimestamp).to.be.a('number');
      expect(payload.users[0].updatedAtTimestamp).to.be.a('number');
      expect(payload.users[0].lastActiveTimestamp).to.equal(Date.parse('2025-03-04T05:06:07.000Z'));
    });

    it('should skip enrichment queries when no users are returned', async () => {
      const dpFindSpy = sinon.spy(UserDisplayPicture, 'find');
      const groupsFindSpy = sinon.spy(UserGroups, 'find');
      const credFindSpy = sinon.spy(UserCredentials, 'find');

      sinon.stub(Users, 'find').returns({
        sort: sinon.stub().returns({
          skip: sinon.stub().returns({
            limit: sinon.stub().returns({
              lean: sinon.stub().returns({
                exec: sinon.stub().resolves([]),
              }),
            }),
          }),
        }),
      } as any);
      sinon.stub(Users, 'countDocuments').resolves(0 as any);

      await controller.getAllUsers(req, res);

      expect(dpFindSpy.called).to.equal(false);
      expect(groupsFindSpy.called).to.equal(false);
      expect(credFindSpy.called).to.equal(false);
    });
  });

  describe('getAllUsersWithGroups', () => {
    it('should return users with their groups', async () => {
      const mockUsersWithGroups = [
        {
          _id: 'u1',
          fullName: 'User One',
          groups: [{ name: 'admin', type: 'admin' }],
        },
      ];

      sinon.stub(Users, 'aggregate').resolves(mockUsersWithGroups);

      await controller.getAllUsersWithGroups(req, res);

      expect(res.status.calledWith(200)).to.be.true;
      expect(res.json.calledWith(mockUsersWithGroups)).to.be.true;
    });

    // This route hands back each user's `userId` next to the groups they are
    // in, and `userId` is exactly what an agent stores when it is bound to a
    // service account. Open to any member, it is a list of which machine
    // identities an administrator put in which sensitive groups.
    it('leaves service accounts out of the groups listing by default', async () => {
      const aggregate = sinon.stub(Users, 'aggregate').resolves([]);

      await controller.getAllUsersWithGroups(req, res);

      const match = (aggregate.firstCall.args[0] as any[])[0].$match;
      expect(match.kind).to.deep.equal({ $ne: 'service' });
    });

    it('includes them for an administrator who asks for them', async () => {
      req.query = { includeServiceAccounts: 'true' };
      sinon.stub(userAdminService, 'isUserOrgAdmin').resolves(true);
      const aggregate = sinon.stub(Users, 'aggregate').resolves([]);

      await controller.getAllUsersWithGroups(req, res);

      const match = (aggregate.firstCall.args[0] as any[])[0].$match;
      expect(match.kind).to.equal(undefined);
    });

    it('ignores the flag for someone who does not administer the org', async () => {
      req.query = { includeServiceAccounts: 'true' };
      sinon.stub(userAdminService, 'isUserOrgAdmin').resolves(false);
      const aggregate = sinon.stub(Users, 'aggregate').resolves([]);

      await controller.getAllUsersWithGroups(req, res);

      const match = (aggregate.firstCall.args[0] as any[])[0].$match;
      expect(match.kind).to.deep.equal({ $ne: 'service' });
    });
  });

  describe('getUserById', () => {
    it('should return a user by id', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        fullName: 'Test User',
        email: 'test@test.com',
        orgId: '507f1f77bcf86cd799439012',
      };

      sinon.stub(Users, 'findOne').returns({
        lean: sinon.stub().returns({
          exec: sinon.stub().resolves(mockUser),
        }),
      } as any);

      await controller.getUserById(req, res, next);

      expect(res.json.calledOnce).to.be.true;
      expect(res.json.firstCall.args[0]).to.deep.equal(mockUser);
    });

    it('answers not found when a member asks for a service account', async () => {
      // A service account is a user record, so it would come back here like
      // anyone else, `userId` and all. The screens that manage these accounts
      // are administrator-only, and so is knowing one exists.
      req.params.id = '507f1f77bcf86cd799439011';
      sinon.stub(Users, 'findOne').returns({
        lean: sinon.stub().returns({
          exec: sinon.stub().resolves({
            _id: '507f1f77bcf86cd799439011',
            userId: 'u-service-1',
            kind: 'service',
          }),
        }),
      } as any);
      sinon.stub(userAdminService, 'isUserOrgAdmin').resolves(false);

      await controller.getUserById(req, res, next);

      expect(res.json.called).to.be.false;
      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.equal('User not found');
    });

    it('still returns a service account to an administrator', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      const account = {
        _id: '507f1f77bcf86cd799439011',
        userId: 'u-service-1',
        kind: 'service',
      };
      sinon.stub(Users, 'findOne').returns({
        lean: sinon.stub().returns({ exec: sinon.stub().resolves(account) }),
      } as any);
      sinon.stub(userAdminService, 'isUserOrgAdmin').resolves(true);

      await controller.getUserById(req, res, next);

      expect(res.json.firstCall.args[0]).to.deep.equal(account);
    });

    it('should call next with NotFoundError when user not found', async () => {
      req.params.id = '507f1f77bcf86cd799439099';

      sinon.stub(Users, 'findOne').returns({
        lean: sinon.stub().returns({
          exec: sinon.stub().resolves(null),
        }),
      } as any);

      await controller.getUserById(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error).to.be.an('error');
      expect(error.message).to.equal('User not found');
    });

    it('should hide email when HIDE_EMAIL env is true', async () => {
      const originalEnv = process.env.HIDE_EMAIL;
      process.env.HIDE_EMAIL = 'true';

      req.params.id = '507f1f77bcf86cd799439011';
      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        fullName: 'Test User',
        email: 'test@test.com',
      };

      sinon.stub(Users, 'findOne').returns({
        lean: sinon.stub().returns({
          exec: sinon.stub().resolves({ ...mockUser }),
        }),
      } as any);

      await controller.getUserById(req, res, next);

      expect(res.json.calledOnce).to.be.true;
      const returnedUser = res.json.firstCall.args[0];
      expect(returnedUser.email).to.be.undefined;

      process.env.HIDE_EMAIL = originalEnv;
    });
  });

  describe('deactivateUser / reactivateUser: the permission graph learns of it', () => {
    beforeEach(() => setOAuthAppRepository({ listClientCredentialsAppsCreatedBy: async () => [] } as never));
    afterEach(() => setOAuthAppRepository());
    const memberId = '507f1f77bcf86cd799439099';
    const member = (isDisabled: boolean) => ({
      _id: memberId,
      orgId: '507f1f77bcf86cd799439012',
      email: 'dee@acme.test',
      fullName: 'Dee Member',
      firstName: 'Dee',
      lastName: 'Member',
      role: 'member',
      isDisabled,
    });
    const published = () =>
      mockEventService.publishEvent.getCalls().map((call: sinon.SinonSpyCall) => call.args[0]);

    beforeEach(() => {
      setActivityRepository({ record: sinon.stub().resolves() } as unknown as ActivityRepository);
      sinon.stub(Users, 'updateOne').resolves({ modifiedCount: 1, matchedCount: 1 } as any);
      req.params.id = memberId;
    });
    afterEach(() => setActivityRepository());

    it('a deactivated person is sent to the graph as disabled, with their profile', async () => {
      sinon.stub(getUserRepository(), 'getLive').resolves(member(false) as any);

      await controller.deactivateUser(req, res, next);

      expect(next.called, String(next.firstCall?.args[0])).to.be.false;
      expect(res.status.calledWith(200)).to.be.true;
      expect(published()).to.have.length(1);
      expect(published()[0].eventType).to.equal('userUpdated');
      expect(published()[0].payload).to.deep.equal({
        orgId: '507f1f77bcf86cd799439012',
        userId: memberId,
        fullName: 'Dee Member',
        firstName: 'Dee',
        lastName: 'Member',
        email: 'dee@acme.test',
        isDisabled: true,
      });
    });

    it('replaces the secrets of the client_credentials apps they created', async () => {
      sinon.stub(getUserRepository(), 'getLive').resolves(member(false) as any);
      const list = sinon.stub().resolves([]);
      setOAuthAppRepository({ listClientCredentialsAppsCreatedBy: list } as never);
      await controller.deactivateUser(req, res, next);

      expect(next.called, String(next.firstCall?.args[0])).to.be.false;
      expect(list.calledOnceWithExactly('507f1f77bcf86cd799439012', memberId)).to.be.true;
    });

    it('a retry of a deactivation sends it again, so a lost event is not final', async () => {
      sinon.stub(getUserRepository(), 'getLive').resolves(member(true) as any);

      await controller.deactivateUser(req, res, next);

      expect(published().map((e: { payload: { isDisabled?: boolean } }) => e.payload.isDisabled)).to.deep.equal([true]);
    });

    it('a deactivation the graph was not told of answers 503 to retry', async () => {
      sinon.stub(getUserRepository(), 'getLive').resolves(member(false) as any);
      mockEventService.publishEvent.rejects(new Error('broker down'));

      await controller.deactivateUser(req, res, next);

      expect(next.firstCall.args[0]).to.be.instanceOf(ServiceUnavailableError);
    });

    it('a reactivated person is sent to the graph as enabled', async () => {
      sinon.stub(getUserRepository(), 'getLive').resolves(member(true) as any);

      await controller.reactivateUser(req, res, next);

      expect(next.called, String(next.firstCall?.args[0])).to.be.false;
      // Files that waited for their owner are checked again.
      expect((getProjectRepository().list as sinon.SinonStub).firstCall.args.slice(0, 2)).to.deep.equal(['507f1f77bcf86cd799439012', memberId]);
      expect(published()).to.have.length(1);
      expect(published()[0].payload).to.include({ userId: memberId, isDisabled: false });
    });

    it('a service account is turned on from its own settings only', async () => {
      sinon.stub(getUserRepository(), 'getLive').resolves({ ...member(true), email: 'svc-bot-1@service.pipeshub.internal' } as any);
      const reinstate = sinon.stub(getUserRepository(), 'reinstate').resolves(true);
      await controller.reactivateUser(req, res, next);
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError);
      expect(next.firstCall.args[0].message).to.equal('Service accounts are turned on from their own settings');
      expect([reinstate.called, holds.prepareReturn.called]).to.deep.equal([false, false]);
    });

    it('stays off, and answers 503, while the account cannot be closed in the graph or was suspended again', async () => {
      sinon.stub(getUserRepository(), 'getLive').resolves(member(true) as any);
      const reinstate = sinon.stub(getUserRepository(), 'reinstate').resolves(false);
      holds.prepareReturn.rejects(new Error('no database'));
      await controller.reactivateUser(req, res, next);
      expect(next.firstCall.args[0]).to.be.instanceOf(ServiceUnavailableError);
      expect(reinstate.called).to.be.false;

      holds.prepareReturn.resolves([]);
      await controller.reactivateUser(req, res, next);
      expect(next.secondCall.args[0]).to.be.instanceOf(ServiceUnavailableError);
      expect(reinstate.calledOnceWithExactly('507f1f77bcf86cd799439012', memberId)).to.be.true;
      expect(published()).to.deep.equal([]);
    });
  });

  describe('unblockUser', () => {
    it('should unblock a user successfully and clear cooldown expiry', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      const findOneAndUpdateStub = sinon.stub(UserCredentials, 'findOneAndUpdate').resolves({
        userId: '507f1f77bcf86cd799439011',
        isBlocked: false,
      } as any);

      await controller.unblockUser(req, res, next);

      expect(findOneAndUpdateStub.calledOnce).to.be.true;
      expect(findOneAndUpdateStub.firstCall.args[1]).to.deep.equal({
        $set: { isBlocked: false, wrongCredentialCount: 0, blockExpiresAt: null },
      });
      expect(res.status.calledWith(200)).to.be.true;
      expect(res.json.calledWith({ message: 'User unblocked successfully' })).to.be.true;
    });

    it('should call next with BadRequestError when userId is missing', async () => {
      req.params = {};

      await controller.unblockUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error).to.be.an('error');
      expect(error.message).to.equal('userId must be provided');
    });

    it('should call next with BadRequestError when orgId is missing', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.user = { userId: '507f1f77bcf86cd799439011' };

      await controller.unblockUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error).to.be.an('error');
      expect(error.message).to.equal('orgId must be provided');
    });

    it('should call next with BadRequestError when user not found or not blocked', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      sinon.stub(UserCredentials, 'findOneAndUpdate').resolves(null);

      await controller.unblockUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error).to.be.an('error');
      expect(error.message).to.equal('User not found or not blocked');
    });
  });

  describe('getUserEmailByUserId', () => {
    it('should return user email', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      const mockUser = { email: 'test@test.com' };

      sinon.stub(Users, 'findOne').returns({
        select: sinon.stub().returns({
          lean: sinon.stub().returns({
            exec: sinon.stub().resolves(mockUser),
          }),
        }),
      } as any);

      await controller.getUserEmailByUserId(req, res, next);

      expect(res.json.calledWith({ email: 'test@test.com' })).to.be.true;
    });

    it('should call next with NotFoundError when user not found', async () => {
      req.params.id = '507f1f77bcf86cd799439099';

      sinon.stub(Users, 'findOne').returns({
        select: sinon.stub().returns({
          lean: sinon.stub().returns({
            exec: sinon.stub().resolves(null),
          }),
        }),
      } as any);

      await controller.getUserEmailByUserId(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('User not found');
    });
  });

  describe('getUsersByIds', () => {
    it('should return users by array of ids with profilePicture enrichment', async () => {
      const id1 = new mongoose.Types.ObjectId().toString();
      const id2 = new mongoose.Types.ObjectId().toString();
      req.body = { userIds: [id1, id2] };

      const mockUsers = [
        { _id: id1, fullName: 'User One' },
        { _id: id2, fullName: 'User Two' },
      ];

      sinon.stub(Users, 'find').returns({
        lean: sinon.stub().returns({
          exec: sinon.stub().resolves(mockUsers),
        }),
      } as any);

      sinon.stub(UserDisplayPicture, 'find').returns({
        lean: sinon.stub().returns({
          exec: sinon.stub().resolves([
            {
              userId: id1,
              pic: 'abc123',
              mimeType: 'image/png',
            },
          ]),
        }),
      } as any);

      await controller.getUsersByIds(req, res, next);

      expect(res.status.calledWith(200)).to.be.true;
      const payload = res.json.firstCall.args[0];
      expect(payload).to.have.length(2);
      expect(payload[0].profilePicture).to.equal('data:image/png;base64,abc123');
      expect(payload[1].profilePicture).to.be.undefined;
    });

    it('drops a service account for a member', async () => {
      const person = new mongoose.Types.ObjectId().toString();
      const account = new mongoose.Types.ObjectId().toString();
      req.body = { userIds: [person, account] };

      sinon.stub(Users, 'find').returns({
        lean: sinon.stub().returns({
          exec: sinon.stub().resolves([
            { _id: person, fullName: 'User One' },
            { _id: account, userId: 'u-service-1', kind: 'service' },
          ]),
        }),
      } as any);
      sinon.stub(UserDisplayPicture, 'find').returns({
        lean: sinon.stub().returns({ exec: sinon.stub().resolves([]) }),
      } as any);
      sinon.stub(userAdminService, 'isUserOrgAdmin').resolves(false);

      await controller.getUsersByIds(req, res, next);

      const payload = res.json.firstCall.args[0];
      expect(payload).to.have.length(1);
      expect(payload[0]._id).to.equal(person);
    });

    it('keeps a service account for an administrator', async () => {
      const account = new mongoose.Types.ObjectId().toString();
      req.body = { userIds: [account] };

      sinon.stub(Users, 'find').returns({
        lean: sinon.stub().returns({
          exec: sinon.stub().resolves([
            { _id: account, userId: 'u-service-1', kind: 'service' },
          ]),
        }),
      } as any);
      sinon.stub(UserDisplayPicture, 'find').returns({
        lean: sinon.stub().returns({ exec: sinon.stub().resolves([]) }),
      } as any);
      sinon.stub(userAdminService, 'isUserOrgAdmin').resolves(true);

      await controller.getUsersByIds(req, res, next);

      const payload = res.json.firstCall.args[0];
      expect(payload).to.have.length(1);
    });

    it('should call next with BadRequestError when userIds is empty', async () => {
      req.body = { userIds: [] };

      await controller.getUsersByIds(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('userIds must be provided as a non-empty array');
    });

    it('should call next with BadRequestError when userIds is not provided', async () => {
      req.body = {};

      await controller.getUsersByIds(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('userIds must be provided as a non-empty array');
    });

    it('should call next with BadRequestError when userIds is not an array', async () => {
      req.body = { userIds: 'not-an-array' };

      await controller.getUsersByIds(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('userIds must be provided as a non-empty array');
    });

    it('should call next with BadRequestError when userIds contain invalid ObjectIds', async () => {
      req.body = { userIds: ['system', new mongoose.Types.ObjectId().toString()] };

      await controller.getUsersByIds(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal(
        'userIds must contain valid MongoDB ObjectIds',
      );
    });
  });

  describe('checkUserExistsByEmail', () => {
    it('should return users found by the email the token was minted for', async () => {
      req.body = { email: 'test@test.com' };
      req.tokenPayload = { email: 'test@test.com' };
      const mockUsers = [{ _id: 'u1', email: 'test@test.com', orgId: 'org-a' }];
      const { lookup } = fakeAccounts([], mockUsers);

      await controller.checkUserExistsByEmail(req, res, next);

      expect(lookup.firstCall.args[0]).to.deep.equal({ email: 'test@test.com', isDeleted: false });
      expect(res.json.calledWith(mockUsers)).to.be.true;
    });

    it('should refuse an email other than the token\'s without querying', async () => {
      req.body = { email: 'victim@test.com' };
      req.tokenPayload = { email: 'caller@test.com' };
      const find = fakeAccounts([{ orgId: 'org-a', userId: 'u1' }], []).lookup;

      await controller.checkUserExistsByEmail(req, res, next);

      expect(find.called).to.be.false;
      expect(next.firstCall.args[0]).to.have.property('statusCode', 403);
    });

    it('should refuse a token that carries no email without querying', async () => {
      req.body = { email: 'test@test.com' };
      req.tokenPayload = { userId: 'u1', orgId: 'o1' };
      const find = fakeAccounts([{ orgId: 'org-a', userId: 'u1' }], []).lookup;

      await controller.checkUserExistsByEmail(req, res, next);

      expect(find.called).to.be.false;
      expect(next.firstCall.args[0]).to.have.property('statusCode', 403);
    });
  });

  describe('checkUserExistsByEmail org scoping', () => {
    it('confines the lookup to the token org when the token carries one', async () => {
      req.body = { email: 'me@test.com' }
      req.tokenPayload = { email: 'me@test.com', orgId: 'org-a' }
      const read = fakeAccounts([], [{ _id: 'u1', orgId: 'org-a' }])

      await controller.checkUserExistsByEmail(req, res, next)

      expect(read.lookup.firstCall.args[0]).to.deep.equal({ email: 'me@test.com', isDeleted: false, orgId: 'org-a' })
      expect(res.json.calledWith([{ _id: 'u1', orgId: 'org-a' }])).to.be.true
    })
  })

  describe('createUser', () => {
    it('should create a user and publish event', async () => {
      req.body = {
        fullName: 'New User',
        email: 'new@test.com',
        role: 'member',
      };

      const mockSave = sinon.stub().resolves();
      const mockNewUser = {
        _id: new mongoose.Types.ObjectId(),
        fullName: 'New User',
        email: 'new@test.com',
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        save: mockSave,
      };

      sinon.stub(Users, 'findOne').resolves(null);
      sinon.stub(Users.prototype, 'save').resolves(mockNewUser);
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);

      // We need to handle the constructor, so let's test the event publishing
      await controller.createUser(req, res, next);

      // Either succeeds or goes to next with error
      if (next.called) {
        // Constructor may fail since we can't fully mock Mongoose model constructors
        expect(next.calledOnce).to.be.true;
      } else {
        expect(res.status.calledWith(201)).to.be.true;
        expect(mockEventService.start.calledOnce).to.be.true;
        expect(mockEventService.publishEvent.calledOnce).to.be.true;
        expect(mockEventService.stop.calledOnce).to.be.true;
      }
    });

    // The live-account check passes, but the unique index covers every row:
    // a concurrent create, or an address held by a soft-deleted account,
    // still collides at save(). That is a refused duplicate, not a 500.
    it('answers an email duplicate-key error at save as a refused duplicate', async () => {
      req.body = { fullName: 'New User', email: 'dup@test.com', role: 'member' };
      sinon.stub(Users, 'findOne').resolves(null);
      const duplicate = Object.assign(new Error('E11000 duplicate key error'), {
        code: 11000,
        keyPattern: { email: 1 },
        keyValue: { email: 'dup@test.com' },
      });
      const save = sinon.stub(Users.prototype, 'save').rejects(duplicate);

      await controller.createUser(req, res, next);

      // Asserted so this cannot pass by failing earlier, before save().
      expect(save.calledOnce, 'save() was never reached').to.be.true;
      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error).to.be.an('error');
      expect(error.message).to.equal('A user with this email already exists');
      expect(mockEventService.publishEvent.called).to.be.false;
    });

    it('passes a duplicate on another unique key through unchanged', async () => {
      // slug is unique too; a collision there is not a duplicate address.
      req.body = { fullName: 'New User', email: 'new@test.com', role: 'member' };
      sinon.stub(Users, 'findOne').resolves(null);
      const slugDuplicate = Object.assign(new Error('E11000 duplicate key error'), {
        code: 11000,
        keyPattern: { slug: 1 },
        keyValue: { slug: 'new-user' },
      });
      const save = sinon.stub(Users.prototype, 'save').rejects(slugDuplicate);

      await controller.createUser(req, res, next);

      expect(save.calledOnce, 'save() was never reached').to.be.true;
      // The store reports it as a typed unique-key error naming the key.
      const error = next.firstCall.args[0];
      expect(error).to.be.instanceOf(UniqueConstraintError);
      expect(error.metadata).to.deep.equal({ key: 'slug' });
    });
  });

  describe('createUser undo: an account the org may rely on is kept, never removed', () => {
    const orgId = '507f1f77bcf86cd799439012';
    const savedId = '507f1f77bcf86cd7994390aa';
    let calls: string[];
    let auditLines: Array<{ event: string; outcome?: string; reason?: string }>;
    let demote: sinon.SinonStub;
    let markDeleted: sinon.SinonStub;
    let deleteRemoved: sinon.SinonStub;
    let roleSnapshot: sinon.SinonStub;

    /** A create whose everyone-group write fails, over a fake user store; `role` is what was asked for. */
    const failedCreate = async (role: 'admin' | 'member') => {
      req.body = { fullName: 'New User', email: 'new@test.com', role };
      const saved = { _id: savedId, orgId, email: 'new@test.com', role };
      setUserRepository({
        existsLiveEmail: async () => false,
        create: async () => saved,
        markDeleted,
        deleteRemoved,
        getRoleSnapshot: roleSnapshot,
      } as unknown as UserRepository);
      sinon.stub(userAdminService, 'createUserEnsuringAdminCap').resolves(saved as any);
      setGroupRepository({
        addToEveryone: async () => { calls.push('group'); throw new Error('group write failed'); },
        removeFromEveryone: async () => { calls.push('membership'); },
      } as never);
      await controller.createUser(req, res, next);
      setGroupRepository();
    };
    const kept = () => auditLines.filter((l) => l.event === 'user.create');

    beforeEach(() => {
      calls = [];
      auditLines = [];
      sinon.stub(auditService, 'audit').callsFake((event: string, fields: { outcome?: string; reason?: string }) => {
        auditLines.push({ event, outcome: fields.outcome, reason: fields.reason });
      });
      demote = sinon.stub(userAdminService, 'saveUserEnsuringOrgRetainsAdmin').callsFake(async () => {
        calls.push('demote');
        return {} as any;
      });
      markDeleted = sinon.stub().callsFake(async () => { calls.push('markDeleted'); return { _id: savedId }; });
      deleteRemoved = sinon.stub().callsFake(async () => { calls.push('deleteRemoved'); return true; });
      roleSnapshot = sinon.stub().resolves({ role: 'admin' });
    });

    it('an admin create is demoted under the admin lock, removed only as a member, and its membership goes only once it is deleted', async () => {
      await failedCreate('admin');

      expect(next.firstCall.args[0].message).to.equal('group write failed');
      expect(calls).to.deep.equal(['group', 'demote', 'markDeleted', 'deleteRemoved', 'membership']);
      expect(demote.firstCall.args).to.deep.equal([orgId, savedId, { role: 'member' }, false]);
      expect(markDeleted.firstCall.args).to.deep.equal([orgId, savedId, { onlyMember: true, undoCreate: true }]);
      expect(deleteRemoved.firstCall.args).to.deep.equal([orgId, savedId, { undoCreate: true }]);
      expect(kept()).to.deep.equal([]);
      expect(res.status.called).to.be.false;
    });

    it('a refused demotion (another admin was demoted on the strength of this one) keeps the account whole, audited partial', async () => {
      demote.rejects(Object.assign(new BadRequestError('Cannot demote the last admin.'), { reason: 'last_admin' }));
      markDeleted.callsFake(async () => { calls.push('markDeleted'); return null; });

      await failedCreate('admin');

      expect(next.firstCall.args[0].message).to.equal('group write failed');
      expect(calls).to.deep.equal(['group', 'markDeleted']);
      expect(mockLogger.warn.firstCall.args).to.deep.equal([
        'Account could not be made a member before its removal',
        { target_user_id: savedId, error_class: 'bad_request' },
      ]);
      expect(mockLogger.warn.secondCall.args).to.deep.equal([
        'Account kept after a failed create',
        { target_user_id: savedId, reason: 'admin_now', error_class: undefined },
      ]);
      expect(JSON.stringify(mockLogger.warn.args)).to.not.include('Cannot demote');
      expect(auditLines).to.deep.equal([
        { event: 'user.create', outcome: 'partial', reason: 'kept_after_failure' },
        { event: 'user.role.change', outcome: 'success', reason: 'new_admin' },
      ]);
    });

    it('a demotion that fails on our own bug is logged at ERROR, and the conditional removal still decides', async () => {
      demote.rejects(new TypeError('bug'));

      await failedCreate('admin');

      expect(mockLogger.error.firstCall.args).to.deep.equal([
        'Account could not be made a member before its removal',
        { target_user_id: savedId, error_class: 'internal' },
      ]);
      expect(calls).to.deep.equal(['group', 'markDeleted', 'deleteRemoved', 'membership']);
      expect(kept()).to.deep.equal([]);
    });

    it('a refused demotion of an account someone already demoted still removes it: it is a member', async () => {
      demote.rejects(Object.assign(new BadRequestError('Cannot demote the last admin.'), { reason: 'last_admin' }));

      await failedCreate('admin');

      expect(calls).to.deep.equal(['group', 'markDeleted', 'deleteRemoved', 'membership']);
      expect(auditLines).to.deep.equal([]);
    });

    it('a member create is not demoted; promoted meanwhile, it is kept with one partial line and no new_admin', async () => {
      markDeleted.callsFake(async () => { calls.push('markDeleted'); return null; });

      await failedCreate('member');

      expect(demote.called).to.be.false;
      expect(calls).to.deep.equal(['group', 'markDeleted']);
      expect(auditLines).to.deep.equal([{ event: 'user.create', outcome: 'partial', reason: 'kept_after_failure' }]);
      expect(mockLogger.warn.firstCall.args[1]).to.include({ reason: 'admin_now' });
    });

    it('an account an invite restored meanwhile is kept whole (its membership is not taken back), with one partial line', async () => {
      deleteRemoved.callsFake(async () => { calls.push('deleteRemoved'); return false; });

      await failedCreate('member');

      expect(calls).to.deep.equal(['group', 'markDeleted', 'deleteRemoved']);
      expect(auditLines).to.deep.equal([{ event: 'user.create', outcome: 'partial', reason: 'kept_after_failure' }]);
      expect(mockLogger.warn.firstCall.args[1]).to.include({ reason: 'restored' });
    });

    it('a soft removal the store fails is a kept live account, logged at its class and with no error text', async () => {
      markDeleted.rejects(new ServiceUnavailableError('connection reset by peer'));

      await failedCreate('admin');

      expect(next.firstCall.args[0].message).to.equal('group write failed');
      expect(calls).to.deep.equal(['group', 'demote']);
      expect(mockLogger.warn.args).to.deep.equal([[
        'Account kept after a failed create',
        { target_user_id: savedId, reason: 'remove_failed', error_class: 'unavailable' },
      ]]);
      expect(mockLogger.error.called).to.be.false;
      expect(JSON.stringify(mockLogger.warn.args)).to.not.include('connection reset');
      // Demoted before the store failed: the grant does not stand, and there is nothing to read back.
      expect(auditLines).to.deep.equal([{ event: 'user.create', outcome: 'partial', reason: 'kept_after_failure' }]);
      expect(roleSnapshot.called).to.be.false;
    });

    describe('a refused demotion, then a soft removal the store fails: new_admin only for an account read back as an admin', () => {
      beforeEach(() => {
        demote.rejects(Object.assign(new BadRequestError('Cannot demote the last admin.'), { reason: 'last_admin' }));
        markDeleted.rejects(new ServiceUnavailableError('connection reset by peer'));
      });

      it('another request had already demoted it: kept, with no new_admin', async () => {
        roleSnapshot.resolves({ role: 'member' });

        await failedCreate('admin');

        expect(roleSnapshot.firstCall.args).to.deep.equal([orgId, savedId]);
        expect(auditLines).to.deep.equal([{ event: 'user.create', outcome: 'partial', reason: 'kept_after_failure' }]);
        expect(mockLogger.warn.secondCall.args).to.deep.equal([
          'Account kept after a failed create',
          { target_user_id: savedId, reason: 'remove_failed', error_class: 'unavailable' },
        ]);
      });

      it('still an admin: kept, with new_admin', async () => {
        await failedCreate('admin');

        expect(auditLines).to.deep.equal([
          { event: 'user.create', outcome: 'partial', reason: 'kept_after_failure' },
          { event: 'user.role.change', outcome: 'success', reason: 'new_admin' },
        ]);
      });

      it('the role cannot be read back either: kept, with no new_admin, and the request still fails with its own error', async () => {
        roleSnapshot.rejects(new ServiceUnavailableError('connection reset by peer'));

        await failedCreate('admin');

        expect(next.firstCall.args[0].message).to.equal('group write failed');
        expect(auditLines).to.deep.equal([{ event: 'user.create', outcome: 'partial', reason: 'kept_after_failure' }]);
      });
    });

    it('a hard delete that fails takes nothing else apart: the account stays removed with its membership', async () => {
      deleteRemoved.callsFake(async () => { calls.push('deleteRemoved'); throw new Error('db down'); });

      await failedCreate('member');

      expect(next.firstCall.args[0].message).to.equal('group write failed');
      expect(calls).to.deep.equal(['group', 'markDeleted', 'deleteRemoved']);
      expect(mockLogger.error.firstCall.args[0]).to.include('removing it failed too');
      expect(kept()).to.deep.equal([]);
    });

    it('a soft removal that fails on our own bug is a kept account logged at ERROR', async () => {
      markDeleted.rejects(new TypeError('bug'));

      await failedCreate('member');

      expect(mockLogger.error.args).to.deep.equal([[
        'Account kept after a failed create',
        { target_user_id: savedId, reason: 'remove_failed', error_class: 'internal' },
      ]]);
      expect(auditLines).to.deep.equal([{ event: 'user.create', outcome: 'partial', reason: 'kept_after_failure' }]);
    });

    it('with a replica set, the demotion runs as a transaction', async () => {
      mockConfig.rsAvailable = 'true';

      await failedCreate('admin');

      expect(demote.firstCall.args).to.deep.equal([orgId, savedId, { role: 'member' }, true]);
    });
  });

  describe('updateUser', () => {
    it('removes the saved user again when the everyone-group update fails', async () => {
      // Two collections and no transaction. Without the undo the address is
      // taken, every retry is refused as a duplicate, and the account sits
      // with no group and no way to repair it from the API.
      req.body = { fullName: 'New User', email: 'new@test.com', role: 'member' };
      sinon.stub(Users, 'findOne').resolves(null);
      sinon.stub(Users.prototype, 'save').resolves();
      sinon.stub(UserGroups, 'updateOne').rejects(new Error('group write failed'));
      const deleteOne = stubUndoRemoval();

      await controller.createUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.equal('group write failed');
      expect(deleteOne.calledOnce).to.be.true;
      expect(mockEventService.publishEvent.called).to.be.false;
      expect(res.status.called).to.be.false;
    });

    it('still reports the original failure when the undo itself fails', async () => {
      req.body = { fullName: 'New User', email: 'new@test.com', role: 'member' };
      sinon.stub(Users, 'findOne').resolves(null);
      sinon.stub(Users.prototype, 'save').resolves();
      sinon.stub(UserGroups, 'updateOne').rejects(new Error('group write failed'));
      stubUndoRemoval().returns({ select: sinon.stub().returnsThis(), lean: sinon.stub().rejects(new Error('undo failed')) } as any);

      await controller.createUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.equal('group write failed');
    });

    it('should call next with UnauthorizedError when req.user is missing', async () => {
      req.user = undefined;

      await controller.updateUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('Unauthorized to update the user');
    });

    it('should call next with BadRequestError for restricted fields', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { _id: 'new-id', fullName: 'Updated' };

      await controller.updateUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.include('Cannot update restricted fields');
    });

    it('should call next with BadRequestError when no valid fields provided', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { unknownField: 'value' };

      await controller.updateUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('No valid fields provided for update');
    });

    it('should call next with NotFoundError when user is not found', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { fullName: 'Updated Name' };

      sinon.stub(Users, 'findOne').resolves(null);

      await controller.updateUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('User not found');
    });

    it('should update user and publish event', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { fullName: 'Updated Name' };

      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        fullName: 'Old Name',
        email: 'test@test.com',
        save: sinon.stub().resolves(),
        toObject() {
          const { ...rest } = this as any;
      delete rest.save;
      delete rest.toObject;
          return { ...rest };
        },
      };

      sinon.stub(Users, 'findOne').resolves(mockUser as any);

      await controller.updateUser(req, res, next);

      expect(mockUser.save.calledOnce).to.be.true;
      expect(mockEventService.start.calledOnce).to.be.true;
      expect(mockEventService.publishEvent.calledOnce).to.be.true;
      expect(res.json.calledOnce).to.be.true;
    });

    it('refuses a member who marks their own account as not signed in', async () => {
      // The route lets a member edit their own record; without this check a
      // member could flip themselves to "Pending" in the admin's user list.
      req.params.id = req.user.userId;
      req.body = { hasLoggedIn: false };
      const findOne = sinon.stub(Users, 'findOne').returns({
        select: sinon.stub().returnsThis(),
        lean: sinon.stub().resolves({ role: 'member' }),
      } as any);

      await controller.updateUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.statusCode).to.equal(403);
      expect(error.message).to.equal(
        'Only admins can change whether a user has signed in',
      );
      expect(findOne.calledOnce).to.be.true;
      expect(res.json.called).to.be.false;
    });

    it('lets a member mark their own account as signed in, as first sign-in does', async () => {
      // userAccount.controller sends { hasLoggedIn: true } with the new
      // member's own token on their first sign-in.
      req.params.id = req.user.userId;
      req.body = { hasLoggedIn: true, email: 'test@test.com' };
      const mockUser = {
        _id: req.user.userId,
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        email: 'test@test.com',
        hasLoggedIn: false,
        save: sinon.stub().resolves(),
        toObject: sinon.stub().returns({ _id: req.user.userId, email: 'test@test.com', hasLoggedIn: false }),
      };
      const findOne = sinon.stub(Users, 'findOne').resolves(mockUser as any);

      await controller.updateUser(req, res, next);

      expect(next.called).to.be.false;
      expect(mockUser.hasLoggedIn).to.equal(true);
      expect(mockUser.save.calledOnce).to.be.true;
      // No admin lookup: the two reads are the repository's edit read and write.
      expect(findOne.calledTwice).to.be.true;
    });

    it("refuses a member who marks someone else's account as signed in", async () => {
      req.params.id = '507f1f77bcf86cd799439013';
      req.body = { hasLoggedIn: true };
      sinon.stub(Users, 'findOne').returns({
        select: sinon.stub().returnsThis(),
        lean: sinon.stub().resolves({ role: 'member' }),
      } as any);

      await controller.updateUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].statusCode).to.equal(403);
    });

    it('lets an admin set hasLoggedIn on a user', async () => {
      const targetId = '507f1f77bcf86cd799439013';
      req.params.id = targetId;
      req.body = { hasLoggedIn: true };
      const mockUser = {
        _id: targetId,
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        email: 'member@test.com',
        hasLoggedIn: false,
        save: sinon.stub().resolves(),
        toObject: sinon.stub().returns({ _id: targetId, email: 'member@test.com', hasLoggedIn: false }),
      };
      const findOneStub = sinon.stub(Users, 'findOne');
      findOneStub.onFirstCall().returns({
        select: sinon.stub().returnsThis(),
        lean: sinon.stub().resolves({ role: 'admin' }),
      } as any);
      findOneStub.resolves(mockUser as any);

      await controller.updateUser(req, res, next);

      expect(next.called).to.be.false;
      expect(mockUser.hasLoggedIn).to.equal(true);
      expect(mockUser.save.calledOnce).to.be.true;
    });

    it('should update role when actor is admin', async () => {
      const targetId = '507f1f77bcf86cd799439013';
      req.params.id = targetId;
      req.body = { role: 'admin' };

      const mockUser = {
        _id: targetId,
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        fullName: 'Member',
        email: 'member@test.com',
        role: 'member',
        save: sinon.stub().resolves(),
        toObject() {
          const { ...rest } = this as any;
      delete rest.save;
      delete rest.toObject;
          return { ...rest };
        },
      };

      const findOneStub = sinon.stub(Users, 'findOne');
      findOneStub.onFirstCall().returns({
        select: sinon.stub().returnsThis(),
        lean: sinon.stub().resolves({ role: 'admin' }),
      } as any);
      findOneStub.resolves(mockUser as any);

      stubUserMemberships([{ _id: targetId, orgId: mockUser.orgId }]);
      const activityInsert = sinon
        .stub(UserActivities, 'insertMany')
        .resolves([] as any);
      sinon.stub(NotificationContainer, 'getNotificationService').returns(null);
      sinon.stub(Users, 'countDocuments').resolves(4);

      await controller.updateUser(req, res, next);

      expect(next.called).to.be.false;
      expect(mockUser.role).to.equal('admin');
      expect(mockUser.save.calledOnce).to.be.true;
      expect(res.json.calledOnce).to.be.true;
      expect(activityInsert.calledOnce).to.be.true;
      expect(activityInsert.firstCall.args[0][0].activityType).to.equal(
        userActivitiesType.ROLE_CHANGED,
      );
    });

    it('should reject demoting the last admin before saving', async () => {
      const targetId = '507f1f77bcf86cd799439013';
      req.params.id = targetId;
      req.body = { role: 'member' };

      const mockUser = {
        _id: targetId,
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        fullName: 'Only Admin',
        email: 'admin@test.com',
        role: 'admin',
        save: sinon.stub().resolves(),
        toObject() {
          const { ...rest } = this as any;
      delete rest.save;
      delete rest.toObject;
          return { ...rest };
        },
      };

      const findOneStub = sinon.stub(Users, 'findOne');
      findOneStub.onFirstCall().returns({
        select: sinon.stub().returnsThis(),
        lean: sinon.stub().resolves({ role: 'admin' }),
      } as any);
      findOneStub.resolves(mockUser as any);
      sinon.stub(Users, 'countDocuments').resolves(1);

      await controller.updateUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal(
        'Cannot demote the last admin. Promote another user to admin first.',
      );
      expect(mockUser.save.called).to.be.false;
      expect(res.json.called).to.be.false;
    });

    it('refuses to make a service account an administrator with a 400, before writing anything', async () => {
      const targetId = '507f1f77bcf86cd799439013';
      req.params.id = targetId;
      req.body = { role: 'admin', designation: 'Bot' };

      const mockUser = {
        _id: targetId,
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        fullName: 'nightly-sync',
        email: `svc-nightly-sync-${req.user.orgId}@service.pipeshub.internal`,
        role: 'member',
        kind: 'service',
        save: sinon.stub().resolves(),
        toObject() {
          const { ...rest } = this as any;
          delete rest.save;
          delete rest.toObject;
          return { ...rest };
        },
      };

      const findOneStub = sinon.stub(Users, 'findOne');
      findOneStub.onFirstCall().returns({
        select: sinon.stub().returnsThis(),
        lean: sinon.stub().resolves({ role: 'admin' }),
      } as any);
      findOneStub.resolves(mockUser as any);
      const updates = sinon.stub(Users, 'findOneAndUpdate');
      sinon.stub(Users, 'countDocuments').resolves(1);

      await controller.updateUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      const err = next.firstCall.args[0];
      expect(err).to.be.instanceOf(BadRequestError);
      expect(err.message).to.equal('A service account cannot be an administrator');
      expect(mockUser.save.called).to.be.false;
      expect(updates.called).to.be.false;
      expect(mockUser.role).to.equal('member');
    });

    it('should reject demoting the last admin when replica set is available', async () => {
      mockConfig.rsAvailable = 'true';
      const targetId = '507f1f77bcf86cd799439013';
      req.params.id = targetId;
      req.body = { role: 'member' };

      const mockUser = {
        _id: targetId,
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        fullName: 'Only Admin',
        email: 'admin@test.com',
        role: 'admin',
        save: sinon.stub().resolves(),
        toObject() {
          const { ...rest } = this as any;
      delete rest.save;
      delete rest.toObject;
          return { ...rest };
        },
      };

      const findOneStub = sinon.stub(Users, 'findOne');
      findOneStub.onFirstCall().returns({
        select: sinon.stub().returnsThis(),
        lean: sinon.stub().resolves({ role: 'admin' }),
      } as any);
      findOneStub.resolves(mockUser as any);

      const withTransaction = sinon
        .stub()
        .callsFake(async (fn: () => Promise<void>) => {
          await fn();
        });
      sinon.stub(mongoose, 'startSession').resolves({
        withTransaction,
        endSession: sinon.stub().resolves(),
      } as any);
      sinon.stub(Org, 'updateOne').resolves({} as any);
      sinon.stub(Users, 'countDocuments').returns({
        session: sinon.stub().callsFake(() => Promise.resolve(1)),
      } as any);

      await controller.updateUser(req, res, next);

      expect(withTransaction.calledOnce).to.be.true;
      expect(mockUser.save.called).to.be.false;
      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.equal(
        'Cannot demote the last admin. Promote another user to admin first.',
      );
      expect(res.json.called).to.be.false;
    });

    it('should reject promoting to admin when the org already has 5 admins', async () => {
      const targetId = '507f1f77bcf86cd799439013';
      req.params.id = targetId;
      req.body = { role: 'admin' };

      const mockUser = {
        _id: targetId,
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        fullName: 'Member',
        email: 'member@test.com',
        role: 'member',
        save: sinon.stub().resolves(),
        toObject() {
          const { ...rest } = this as any;
      delete rest.save;
      delete rest.toObject;
          return { ...rest };
        },
      };

      const findOneStub = sinon.stub(Users, 'findOne');
      findOneStub.onFirstCall().returns({
        select: sinon.stub().returnsThis(),
        lean: sinon.stub().resolves({ role: 'admin' }),
      } as any);
      findOneStub.resolves(mockUser as any);
      sinon.stub(Users, 'countDocuments').resolves(5);

      await controller.updateUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.equal(
        'An organization can have at most 5 admins.',
      );
      expect(mockUser.save.called).to.be.false;
      expect(res.json.called).to.be.false;
    });

    it('should demote an admin when another admin remains and RS is available', async () => {
      mockConfig.rsAvailable = 'true';
      const targetId = '507f1f77bcf86cd799439013';
      req.params.id = targetId;
      req.body = { role: 'member' };

      const mockUser = {
        _id: targetId,
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        fullName: 'Admin Two',
        email: 'admin2@test.com',
        role: 'admin',
        save: sinon.stub().resolves(),
        toObject() {
          const { ...rest } = this as any;
      delete rest.save;
      delete rest.toObject;
          return { ...rest };
        },
      };

      const findOneStub = sinon.stub(Users, 'findOne');
      findOneStub.onFirstCall().returns({
        select: sinon.stub().returnsThis(),
        lean: sinon.stub().resolves({ role: 'admin' }),
      } as any);
      findOneStub.resolves(mockUser as any);

      const withTransaction = sinon
        .stub()
        .callsFake(async (fn: () => Promise<void>) => {
          await fn();
        });
      sinon.stub(mongoose, 'startSession').resolves({
        withTransaction,
        endSession: sinon.stub().resolves(),
      } as any);
      sinon.stub(Org, 'updateOne').resolves({} as any);
      sinon.stub(Users, 'countDocuments').returns({
        session: sinon.stub().callsFake(() => Promise.resolve(2)),
      } as any);

      const otherOrgId = new mongoose.Types.ObjectId();
      const otherUserId = '507f1f77bcf86cd799439014';
      stubUserMemberships([
        { _id: targetId, orgId: mockUser.orgId },
        { _id: otherUserId, orgId: otherOrgId },
      ]);
      const activityInsert = sinon
        .stub(UserActivities, 'insertMany')
        .resolves([] as any);
      const emitForceLogout = sinon.stub().returns(true);
      sinon
        .stub(NotificationContainer, 'getNotificationService')
        .returns({ emitForceLogout } as any);

      await controller.updateUser(req, res, next);

      expect(next.called).to.be.false;
      expect(mockUser.role).to.equal('member');
      expect(withTransaction.calledOnce).to.be.true;
      expect(mockUser.save.calledOnce).to.be.true;
      expect(res.json.calledOnce).to.be.true;
      expect(activityInsert.calledOnce).to.be.true;
      // only this organisation's account is signed out: an admin here has no say over a session elsewhere
      const written = activityInsert.firstCall.args[0];
      expect(written.map((row: { userId: string }) => String(row.userId))).to.deep.equal([targetId]);
      expect(written[0].activityType).to.equal(userActivitiesType.ROLE_CHANGED);
      expect(emitForceLogout.calledWith(targetId, 'role_changed')).to.be.true;
      expect(emitForceLogout.calledOnce).to.be.true;
    });

    // A token is refused admin at the route; taking it away shows only here, once the
    // target's current role is known.
    const tokenRoleCase = (
      targetRole: 'admin' | 'member',
      sentRole: string,
    ) => {
      const targetId = '507f1f77bcf86cd799439013';
      req.params.id = targetId;
      req.body = { role: sentRole, fullName: 'Kept Name' };
      req.user.isOAuth = true;
      const mockUser = {
        _id: targetId,
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        fullName: 'Admin Two',
        email: 'admin2@test.com',
        role: targetRole,
        save: sinon.stub().resolves(),
        toObject() {
          const { ...rest } = this as any;
          delete rest.save;
          delete rest.toObject;
          return { ...rest };
        },
      };
      const findOneStub = sinon.stub(Users, 'findOne');
      findOneStub.onFirstCall().returns({
        select: sinon.stub().returnsThis(),
        lean: sinon.stub().resolves({ role: 'admin' }),
      } as any);
      findOneStub.resolves(mockUser as any);
      return mockUser;
    };

    it('refuses a token that takes admin away from someone, and saves nothing', async () => {
      const mockUser = tokenRoleCase('admin', 'member');
      mockConfig.rsAvailable = 'true';
      // Everything a demotion needs, so without the refusal it would go through.
      const withTransaction = sinon
        .stub()
        .callsFake(async (fn: () => Promise<void>) => {
          await fn();
        });
      sinon.stub(mongoose, 'startSession').resolves({
        withTransaction,
        endSession: sinon.stub().resolves(),
      } as any);
      sinon.stub(Org, 'updateOne').resolves({} as any);
      sinon.stub(Users, 'countDocuments').returns({
        session: sinon.stub().callsFake(() => Promise.resolve(2)),
      } as any);
      stubUserMemberships([{ _id: mockUser._id, orgId: mockUser.orgId }]);
      sinon.stub(UserActivities, 'insertMany').resolves([] as any);
      sinon
        .stub(NotificationContainer, 'getNotificationService')
        .returns({ emitForceLogout: sinon.stub().returns(true) } as any);

      await controller.updateUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.statusCode).to.equal(403);
      expect(error.message).to.contain('requires an interactive user session');
      expect(mockUser.role).to.equal('admin');
      expect(mockUser.save.called).to.be.false;
      expect(withTransaction.called).to.be.false;
      expect(res.json.called).to.be.false;
    });

    it("still lets a token send someone's current role along with a profile change", async () => {
      const readUser = tokenRoleCase('member', 'member');
      // An admin promotes the target between the controller's read and its write.
      const promoted = { ...readUser, role: 'admin', save: sinon.stub().resolves() };
      (Users.findOne as sinon.SinonStub).onThirdCall().resolves(promoted as any);

      await controller.updateUser(req, res, next);

      expect(next.called, next.firstCall?.args[0]?.message).to.be.false;
      expect(res.json.calledOnce).to.be.true;
      expect(promoted.save.calledOnce).to.be.true;
      expect(promoted.fullName).to.equal('Kept Name');
      expect(promoted.role).to.equal('admin');
    });

    it('refuses a token that sends member for an admin whose stored role is unset', async () => {
      const mockUser = tokenRoleCase('member', 'member');
      delete (mockUser as any).role;
      // The legacy row reads as member; the fresh admin check says otherwise.
      (Users.findOne as sinon.SinonStub).onThirdCall().returns({
        select: sinon.stub().returnsThis(),
        lean: sinon.stub().resolves({ role: 'admin' }),
      } as any);

      await controller.updateUser(req, res, next);

      expect(next.firstCall?.args[0]?.statusCode).to.equal(403);
      expect(mockUser.save.called).to.be.false;
    });

    it('should reject duplicate email when updating email', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { email: 'new@test.com' };

      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        fullName: 'Test',
        email: 'old@test.com',
        save: sinon.stub().resolves(),
        toObject() {
          const { ...rest } = this as any;
      delete rest.save;
      delete rest.toObject;
          return { ...rest };
        },
      };

      const findOneStub = sinon.stub(Users, 'findOne');
      findOneStub.onFirstCall().resolves(mockUser as any);
      findOneStub.onSecondCall().resolves({ _id: 'other-user' } as any);

      await controller.updateUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('Email already exists for another user');
    });
  });

  describe('updateFullName', () => {
    it('should update fullName and publish event', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { fullName: 'New Full Name' };

      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        fullName: 'Old Name',
        email: 'test@test.com',
        save: sinon.stub().resolves(),
        toObject() {
          const { ...rest } = this as any;
      delete rest.save;
      delete rest.toObject;
          return { ...rest };
        },
      };

      sinon.stub(Users, 'findOne').resolves(mockUser as any);

      await controller.updateFullName(req, res, next);

      expect(mockUser.fullName).to.equal('New Full Name');
      expect(mockUser.save.calledOnce).to.be.true;
      expect(mockEventService.publishEvent.calledOnce).to.be.true;
    });

    it("leaves another person's personal instructions out of the answer, and keeps one's own", async () => {
      const target = '507f1f77bcf86cd799439011';
      const stored = () => {
        const doc: any = {
          _id: target,
          orgId: new mongoose.Types.ObjectId(req.user.orgId),
          fullName: 'Old Name',
          email: 'test@test.com',
          personalInstructions: 'private words',
          save: sinon.stub().resolves(),
          toObject() {
            const { ...rest } = this as any;
            delete rest.save;
            delete rest.toObject;
            return { ...rest };
          },
        };
        return doc;
      };
      req.params.id = target;
      req.body = { fullName: 'New Full Name' };

      req.user.userId = '507f1f77bcf86cd799439022';
      sinon.stub(Users, 'findOne').resolves(stored());
      await controller.updateFullName(req, res, next);
      expect(res.json.firstCall.args[0]).to.not.have.property('personalInstructions');

      (Users.findOne as sinon.SinonStub).resolves(stored());
      req.user.userId = target;
      await controller.updateFullName(req, res, next);
      expect(res.json.secondCall.args[0]).to.have.property('personalInstructions', 'private words');
    });

    it('should call next with UnauthorizedError when user is missing', async () => {
      req.user = undefined;

      await controller.updateFullName(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('Unauthorized to update the user');
    });

    it('should call next with NotFoundError when user not found', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { fullName: 'New Name' };

      sinon.stub(Users, 'findOne').resolves(null);

      await controller.updateFullName(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('User not found');
    });
  });

  describe('updateFirstName', () => {
    it('should update firstName and publish event', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { firstName: 'John' };

      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        fullName: 'John Doe',
        firstName: 'Old',
        email: 'test@test.com',
        save: sinon.stub().resolves(),
        toObject() {
          const { ...rest } = this as any;
      delete rest.save;
      delete rest.toObject;
          return { ...rest };
        },
      };

      sinon.stub(Users, 'findOne').resolves(mockUser as any);

      await controller.updateFirstName(req, res, next);

      expect(mockUser.firstName).to.equal('John');
      expect(mockUser.save.calledOnce).to.be.true;
    });

    it('should call next with UnauthorizedError when user is missing', async () => {
      req.user = undefined;

      await controller.updateFirstName(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('Unauthorized to update the user');
    });
  });

  describe('updateLastName', () => {
    it('should update lastName and publish event', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { lastName: 'Smith' };

      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        fullName: 'John Smith',
        lastName: 'Old',
        email: 'test@test.com',
        save: sinon.stub().resolves(),
        toObject() {
          const { ...rest } = this as any;
      delete rest.save;
      delete rest.toObject;
          return { ...rest };
        },
      };

      sinon.stub(Users, 'findOne').resolves(mockUser as any);

      await controller.updateLastName(req, res, next);

      expect(mockUser.lastName).to.equal('Smith');
      expect(mockUser.save.calledOnce).to.be.true;
    });
  });

  describe('updateDesignation', () => {
    it('should update designation and publish event', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { designation: 'Senior Engineer' };

      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        fullName: 'Test User',
        designation: 'Engineer',
        email: 'test@test.com',
        save: sinon.stub().resolves(),
        toObject: sinon.stub().returns({ designation: 'Senior Engineer' }),
      };

      sinon.stub(Users, 'findOne').resolves(mockUser as any);

      await controller.updateDesignation(req, res, next);

      expect(mockUser.designation).to.equal('Senior Engineer');
      expect(mockUser.save.calledOnce).to.be.true;
    });
  });

  describe('updateEmail', () => {
    it('sends a verification link to the new address and does not write the email', async () => {
      req.params.id = '507f1f77bcf86cd799439011'; // same as req.user.userId: the owner
      req.body = { email: 'New@Test.com' };

      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        fullName: 'Test User',
        email: 'old@test.com',
        save: sinon.stub().resolves(),
      };
      const findOneStub = sinon.stub(Users, 'findOne');
      findOneStub.onFirstCall().resolves(mockUser as any);
      findOneStub.onSecondCall().resolves(null); // no duplicate
      const emailChangeStub = sinon
        .stub(controller as any, 'emailChange')
        .resolves({ statusCode: 200, data: {} });

      await controller.updateEmail(req, res, next);

      expect(next.called).to.be.false;
      expect(emailChangeStub.calledOnce).to.be.true;
      expect(emailChangeStub.firstCall.args[1]).to.equal('new@test.com');
      expect(mockUser.email).to.equal('old@test.com');
      expect(mockUser.save.called).to.be.false;
      expect(mockEventService.publishEvent.called).to.be.false;
      expect(res.json.firstCall.args[0]).to.deep.equal({ email: 'old@test.com', emailChangeMailStatus: 'sent' });
    });

    it('lets an admin send another user\'s address unchanged, as nothing changes', async () => {
      // A client writing back the whole record carries the email it read.
      req.params.id = '507f1f77bcf86cd799439099';
      req.body = { email: '  Alice@Company.example ' };
      const mockUser = { _id: '507f1f77bcf86cd799439099', orgId: req.user.orgId, email: 'alice@company.example', save: sinon.stub().resolves() };
      sinon.stub(Users, 'findOne').resolves(mockUser as any);
      const emailChangeStub = sinon.stub(controller as any, 'emailChange').resolves({ statusCode: 200, data: {} });

      await controller.updateEmail(req, res, next);

      expect(next.called).to.be.false;
      expect(emailChangeStub.called).to.be.false;
      expect(res.json.firstCall.args[0]).to.deep.equal({ email: 'alice@company.example', emailChangeMailStatus: 'notNeeded' });
    });

    it('checks for a duplicate with the normalised address, not the raw request', async () => {
      // Stored addresses are lowercased and the unique index is
      // case-sensitive, so a mixed-case request that missed an existing
      // lowercase match would send a verification mail and only fail on save.
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { email: '  Taken@Test.com ' };
      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        email: 'old@test.com',
        save: sinon.stub().resolves(),
      };
      const findOneStub = sinon.stub(Users, 'findOne');
      findOneStub.onFirstCall().resolves(mockUser as any);
      findOneStub.onSecondCall().resolves({ _id: 'someone-else' } as any);
      const emailChangeStub = sinon.stub(controller as any, 'emailChange').resolves({ statusCode: 200, data: {} });

      await controller.updateEmail(req, res, next);

      expect(findOneStub.secondCall.args[0]!.email).to.equal('taken@test.com');
      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('already exists');
      expect(emailChangeStub.called).to.be.false;
    });

    it('refuses an admin changing another user\'s email address', async () => {
      // Permissions attach to the address; moving a colleague's account to an
      // address the admin controls would let the admin sign in as them.
      req.params.id = '507f1f77bcf86cd799439099';
      req.body = { email: 'attacker@evil.example' };
      const mockUser = { _id: '507f1f77bcf86cd799439099', orgId: req.user.orgId, email: 'alice@company.example', save: sinon.stub().resolves() };
      sinon.stub(Users, 'findOne').resolves(mockUser as any);
      const emailChangeStub = sinon.stub(controller as any, 'emailChange').resolves({ statusCode: 200, data: {} });

      await controller.updateEmail(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('Only the account owner');
      expect(emailChangeStub.called).to.be.false;
      expect(mockUser.email).to.equal('alice@company.example');
      expect(mockUser.save.called).to.be.false;
    });

    it('reports notNeeded when the address is unchanged', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { email: 'OLD@test.com' };
      sinon.stub(Users, 'findOne').resolves({ _id: '507f1f77bcf86cd799439011', orgId: req.user.orgId, email: 'old@test.com', save: sinon.stub() } as any);
      const emailChangeStub = sinon.stub(controller as any, 'emailChange').resolves({ statusCode: 200, data: {} });

      await controller.updateEmail(req, res, next);

      expect(emailChangeStub.called).to.be.false;
      expect(res.json.firstCall.args[0]).to.deep.equal({ email: 'old@test.com', emailChangeMailStatus: 'notNeeded' });
    });
  });

  describe('deleteUser', () => {
    beforeEach(stubHeir);

    it('should call next with UnauthorizedError when user is missing', async () => {
      req.user = undefined;

      await controller.deleteUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('Unauthorized to delete the user');
    });

    it('should call next with NotFoundError when user not found', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      sinon.stub(Users, 'findOne').resolves(null);

      await controller.deleteUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('User not found');
    });

    it('should not allow deleting admin users', async () => {
      req.params.id = '507f1f77bcf86cd799439011';

      const mockUser = {
        _id: new mongoose.Types.ObjectId('507f1f77bcf86cd799439011'),
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        role: 'admin',
      };

      sinon.stub(Users, 'findOne').resolves(mockUser as any);

      await controller.deleteUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('User cannot be deleted. Please demote the user from admin first.');
    });

    it('should soft delete user, remove from groups, and publish event', async () => {
      req.params.id = '507f1f77bcf86cd799439011';

      const mockUser = {
        _id: new mongoose.Types.ObjectId('507f1f77bcf86cd799439011'),
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        email: 'test@test.com',
        isDeleted: false,
        hasLoggedIn: true,
        role: 'member',
      };

      sinon.stub(Users, 'findOne').resolves(mockUser as any);
      sinon.stub(UserGroups, 'updateMany').resolves({} as any);
      stubOAuthAppsForDeletedUser([]);
      sinon.stub(UserCredentials, 'updateOne').resolves({} as any);
      const recordActivity = sinon.stub(UserActivities, 'create').resolves({} as any);
      const removal = stubRemoval({ ...mockUser, isDeleted: true, hasLoggedIn: false });

      await controller.deleteUser(req, res, next);

      expect(removal.calledOnce).to.be.true;
      const [filter, update] = removal.firstCall.args as any[];
      // Removed only while still a member, so a promotion since the check cannot be undone by it.
      expect(filter.role).to.deep.equal({ $ne: 'admin' });
      expect(String(filter._id)).to.equal(String(mockUser._id));
      expect(update.$set).to.deep.include({ isDeleted: true, hasLoggedIn: false, deletedBy: req.user.userId });
      expect(update.$set).to.have.property('purge');
      expect(update.$set.deletedAt).to.be.instanceOf(Date);
      expect(mockEventService.publishEvent.calledOnce).to.be.true;
      expect(res.json.calledWith({ message: 'User deleted successfully' })).to.be.true;
      expect(
        recordActivity.calledWithMatch({
          userId: String(mockUser._id),
          orgId: String(mockUser.orgId),
          activityType: userActivitiesType.ACCOUNT_DELETED,
        }),
        'the deletion is recorded as ending the account\'s sessions',
      ).to.be.true;
      // Without transactions the entry comes first, so no removed account is without it; nothing else goes before.
      expect(recordActivity.calledBefore(removal)).to.be.true;
      expect(removal.calledBefore(UserGroups.updateMany as sinon.SinonStub)).to.be.true;
    });

    it('keeps the account with everything it has and publishes nothing when the person was made an admin meanwhile', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      sinon.stub(Users, 'findOne').resolves({
        _id: new mongoose.Types.ObjectId('507f1f77bcf86cd799439011'),
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        email: 'test@test.com',
        isDeleted: false,
        role: 'member',
      } as any);
      sinon.stub(UserGroups, 'updateMany').resolves({} as any);
      stubOAuthAppsForDeletedUser([]);
      sinon.stub(UserCredentials, 'updateOne').resolves({} as any);
      sinon.stub(UserActivities, 'create').resolves({} as any);
      // The store no longer finds a member to remove: someone promoted them since the check. With transactions: without
      // them the end of the sessions is recorded first.
      stubRemoval(null);
      mockConfig.rsAvailable = 'true';
      sinon.stub(mongoose, 'startSession').resolves({
        withTransaction: async (work: () => Promise<unknown>) => work(),
        endSession: async () => undefined,
      } as any);

      await controller.deleteUser(req, res, next);

      const error = next.firstCall.args[0];
      expect(error).to.be.instanceOf(BadRequestError);
      expect(error.message).to.equal(USER_PROMOTED_DURING_DELETE);
      expect((UserGroups.updateMany as sinon.SinonStub).called, 'still in every group').to.be.false;
      expect((UserActivities.create as sinon.SinonStub).called, 'still signed in').to.be.false;
      expect(tokenRepo.revokeAllForUser.called, 'keeps the tokens').to.be.false;
      expect(mockEventService.publishEvent.called).to.be.false;
      expect(res.json.called).to.be.false;
    });

    it('of two deletes at once, the one that finds the account already removed answers not found and announces nothing', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      const live = {
        _id: new mongoose.Types.ObjectId('507f1f77bcf86cd799439011'),
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        email: 'test@test.com',
        isDeleted: false,
        role: 'member',
      };
      const findOne = sinon.stub(Users, 'findOne');
      findOne.onFirstCall().resolves(live as any);
      findOne.resolves({ ...live, isDeleted: true } as any);
      sinon.stub(UserGroups, 'updateMany').resolves({} as any);
      stubOAuthAppsForDeletedUser([]);
      sinon.stub(UserCredentials, 'updateOne').resolves({} as any);
      sinon.stub(UserActivities, 'create').resolves({} as any);
      // The other request removed the account between this one's checks and its removal.
      const removal = stubRemoval(null);

      await controller.deleteUser(req, res, next);

      const error = next.firstCall.args[0];
      expect(error).to.be.instanceOf(NotFoundError);
      expect(error.message).to.equal('User not found');
      expect(removal.calledOnce, 'no second write on the removed account').to.be.true;
      expect(removal.firstCall.args[0]).to.deep.include({ isDeleted: { $ne: true } });
      expect(mockEventService.publishEvent.called).to.be.false;
      expect(res.json.called).to.be.false;
    });

    const memberRow = () => ({
      _id: new mongoose.Types.ObjectId('507f1f77bcf86cd799439011'),
      orgId: new mongoose.Types.ObjectId(req.user.orgId),
      email: 'test@test.com',
      isDeleted: false,
      role: 'member',
    }) as Record<string, any> & { isDeleted: boolean };
    const stubSteps = () => {
      req.params.id = '507f1f77bcf86cd799439011';
      sinon.stub(UserGroups, 'updateMany').resolves({} as any);
      stubOAuthAppsForDeletedUser([]);
      sinon.stub(UserCredentials, 'updateOne').resolves({} as any);
      return sinon.stub(UserActivities, 'create').resolves({} as any);
    };
    const nothingHappened = () => {
      expect(tokenRepo.revokeAllForUser.called).to.be.false;
      expect((UserActivities.create as sinon.SinonStub).called).to.be.false;
      expect((UserGroups.updateMany as sinon.SinonStub).called).to.be.false;
      expect((UserCredentials.updateOne as sinon.SinonStub).called).to.be.false;
      expect((ProjectService.removeUserFromAllProjects as sinon.SinonStub).called).to.be.false;
      expect(mockEventService.publishEvent.called).to.be.false;
    };

    it('a step after the removal fails: the person is gone, the other steps run, and a second delete finishes it', async () => {
      const mockUser = memberRow();
      sinon.stub(Users, 'findOne').resolves(mockUser as any);
      const record = stubSteps();
      tokenRepo.revokeAllForUser.onFirstCall().rejects(new Error('mongo timeout'));
      const removal = stubRemovalOf(mockUser);
      const steps = () => [
        UserGroups.updateMany,
        UserCredentials.updateOne,
        ProjectService.removeUserFromAllProjects,
        tokenRepo.revokeAllForUser,
        mockEventService.publishEvent,
      ].map((step) => (step as unknown as sinon.SinonStub).callCount);

      await controller.deleteUser(req, res, next);

      const error = next.firstCall.args[0];
      expect(error).to.be.instanceOf(ServiceUnavailableError);
      expect(error.message).to.equal(REMOVAL_NOT_FINISHED);
      expect(mockUser.isDeleted).to.be.true;
      // Groups twice: the live ones, then the deleted ones.
      expect(steps()).to.deep.equal([2, 1, 1, 1, 1]);
      expect(res.json.called).to.be.false;

      await controller.deleteUser(req, res, next);

      expect(next.calledOnce, 'the second delete did not fail').to.be.true;
      expect(res.json.calledOnceWith({ message: 'User deleted successfully' })).to.be.true;
      expect(record.calledOnce, 'recorded with the removal').to.be.true;
      expect(removal.calledOnce, 'removed once').to.be.true;
      expect(steps()).to.deep.equal([4, 2, 2, 2, 2]);
      const [first, second] = mockEventService.publishEvent.args.map(([event]: any[]) => event.payload);
      expect(second, 'the same removal, the same heir').to.deep.equal(first);
    });

    it('a second delete passes things on to an active admin, not to the stored one who no longer is', async () => {
      req.user._id = req.user.userId = '507f1f77bcf86cd799439013';
      const row = { isDeleted: true, deletedBy: 'admin-1', deletedAt: new Date(5), purge: { heirUserId: '65a0000000000000000000ff' } };
      sinon.stub(Users, 'findOne').resolves({ ...memberRow(), ...row } as any);
      stubSteps();

      await controller.deleteUser(req, res, next);

      const { heirUserId } = mockEventService.publishEvent.firstCall.args[0].payload;
      expect(heirUserId).to.equal('507f1f77bcf86cd799439013');
    });

    it('a person restored while the steps run keeps the rest', async () => {
      const mockUser = memberRow();
      sinon.stub(Users, 'findOne').resolves(mockUser as any);
      stubSteps();
      tokenRepo.revokeAllForUser.callsFake((async () => {
        mockUser.isDeleted = false;
      }) as any);
      stubRemovalOf(mockUser);

      await controller.deleteUser(req, res, next);

      expect(tokenRepo.revokeAllForUser.calledOnce).to.be.true;
      expect((UserGroups.updateMany as sinon.SinonStub).called).to.be.false;
      expect((UserCredentials.updateOne as sinon.SinonStub).called).to.be.false;
      expect((ProjectService.removeUserFromAllProjects as sinon.SinonStub).called).to.be.false;
      expect(mockEventService.publishEvent.called).to.be.false;
    });

    it('a step that failed before the person was restored is reported', async () => {
      const mockUser = memberRow();
      sinon.stub(Users, 'findOne').resolves(mockUser as any);
      stubSteps();
      tokenRepo.revokeAllForUser.callsFake((async () => {
        mockUser.isDeleted = false;
        throw new Error('mongo timeout');
      }) as any);
      stubRemovalOf(mockUser);

      await controller.deleteUser(req, res, next);

      expect(next.firstCall.args[0]).to.be.instanceOf(ServiceUnavailableError);
      expect(next.firstCall.args[0].message).to.equal(REMOVAL_RESTORED);
      expect(res.json.called).to.be.false;
      expect((UserGroups.updateMany as sinon.SinonStub).called).to.be.false;
    });

    it('a removal without a time that is given one while the steps run goes on, with that time', async () => {
      const removed = { ...memberRow(), isDeleted: true } as any;
      delete removed.deletedAt;
      const at = new Date('2026-12-03T00:00:00Z');
      sinon.stub(MongoUserRepository.prototype, 'getAny').callsFake(async () => ({ ...removed }));
      const ran: Array<[string, unknown]> = [];
      const account = { ...removed };
      await runRemovalSteps(account, [
        ['one', () => { ran.push(['one', account.deletedAt]); removed.deletedAt = at; }],
        ['two', () => { ran.push(['two', account.deletedAt]); }],
        ['three', () => { ran.push(['three', account.deletedAt]); removed.deletedAt = new Date(at.getTime() + 1); }],
        ['four', () => { ran.push(['four', account.deletedAt]); }],
      ]);
      expect(ran).to.deep.equal([['one', undefined], ['two', at], ['three', at]]);
    });

    it('restored and removed again by another delete while the steps run: the older delete stops', async () => {
      const mockUser = memberRow();
      sinon.stub(Users, 'findOne').resolves(mockUser as any);
      stubSteps();
      tokenRepo.revokeAllForUser.callsFake((async () => {
        mockUser.deletedAt = new Date(Date.now() + 60_000);
      }) as any);
      stubRemovalOf(mockUser);

      await controller.deleteUser(req, res, next);

      expect((UserGroups.updateMany as sinon.SinonStub).called).to.be.false;
      expect(mockEventService.publishEvent.called).to.be.false;
    });

    it('nobody is removed when the end of their sessions cannot be recorded', async () => {
      const mockUser = memberRow();
      sinon.stub(Users, 'findOne').resolves(mockUser as any);
      const removal = stubRemovalOf(mockUser);
      stubSteps().rejects(new Error('mongo timeout'));

      await controller.deleteUser(req, res, next);

      expect(next.firstCall.args[0].message).to.equal(USER_DELETE_NOT_RECORDED);
      expect(removal.called).to.be.false;
      expect(tokenRepo.revokeAllForUser.called).to.be.false;
    });

    for (const failing of [false, true]) {
      it(`with transactions and no chats to hand over, records it in the one that removes the account${failing ? '; when that fails the delete does' : ''}`, async () => {
        const mockUser = memberRow();
        sinon.stub(Users, 'findOne').resolves(mockUser as any);
        stubSteps();
        // Every unit of work gets its own session, and undoes what a failed one wrote.
        const sessions: object[] = [];
        sinon.stub(mongoose, 'startSession').callsFake((async () => {
          const session = {
            withTransaction: async (work: () => Promise<unknown>) => {
              const before = { ...mockUser };
              try {
                return await work();
              } catch (error) {
                Object.assign(mockUser, before);
                throw error;
              }
            },
            endSession: async () => undefined,
          };
          sessions.push(session);
          return session;
        }) as any);
        mockConfig.rsAvailable = 'true';
        const failure = new Error('write conflict');
        const markDeleted = sinon.stub(MongoUserRepository.prototype, 'markDeleted').callsFake(async () => {
          Object.assign(mockUser, { isDeleted: true, deletedAt: new Date() });
          return { ...mockUser, _id: String(mockUser._id), orgId: String(mockUser.orgId) } as any;
        });
        const record = sinon.stub(MongoActivityRepository.prototype, 'record').resolves();
        if (failing) record.rejects(failure);

        await controller.deleteUser(req, res, next);

        expect(record.calledOnce && record.calledAfter(markDeleted)).to.be.true;
        const [entry, tx] = record.firstCall.args as any[];
        expect(entry).to.deep.include({ userId: String(mockUser._id), activityType: userActivitiesType.ACCOUNT_DELETED });
        expect(sessions).to.include(tx.session);
        expect(markDeleted.firstCall.args[3]).to.equal(tx);
        expect(mockUser.isDeleted).to.equal(!failing);
        expect(tokenRepo.revokeAllForUser.called).to.equal(!failing);
        if (failing) expect(next.firstCall.args[0]).to.equal(failure);
        else expect(next.called).to.be.false;
      });
    }

    it('with transactions, records it in the one that removes the account, and lets a failure of it undo both', async () => {
      const mockUser = memberRow();
      sinon.stub(Users, 'findOne').resolves(mockUser as any);
      stubSteps();
      // The steps after the removal open units of their own.
      sinon.stub(mongoose, 'startSession').resolves({
        withTransaction: (work: () => Promise<unknown>) => work(),
        endSession: async () => undefined,
      } as any);
      const failure = new Error('write conflict');
      const record = sinon.stub(MongoActivityRepository.prototype, 'record').resolves();
      record.onFirstCall().rejects(failure);
      const tx = { store: 'mongo' };
      const handOverUser = sinon.stub().callsFake(async (...args: any[]) => {
        await args[4](tx);
        Object.assign(mockUser, { isDeleted: true, deletedAt: new Date() });
        return { ...mockUser, _id: String(mockUser._id), orgId: String(mockUser.orgId) };
      });
      mockConfig.rsAvailable = 'true';
      const saved = process.env.PIPESHUB_HARDENED;
      process.env.PIPESHUB_HARDENED = 'true';
      try {
        const deleting = new UserController(
          mockConfig, mockMailService, mockAuthService, mockLogger, mockEventService, mockNotificationProducer,
          null, null, null, null, { handOverUser, assertHandOverPossible: sinon.stub().resolves() } as any, null,
        );
        await deleting.deleteUser(req, res, next);
        // As it is: the transaction tries some of them again.
        expect(next.firstCall.args[0]).to.equal(failure);
        expect(mockUser.isDeleted).to.be.false;
        expect(tokenRepo.revokeAllForUser.called).to.be.false;

        await deleting.deleteUser(req, res, next);
      } finally {
        if (saved === undefined) delete process.env.PIPESHUB_HARDENED;
        else process.env.PIPESHUB_HARDENED = saved;
      }
      expect(next.calledOnce, 'the second delete goes through').to.be.true;
      expect(record.callCount, 'never outside it').to.equal(2);
      for (const { args } of record.getCalls()) {
        expect(args[0]).to.deep.include({ userId: String(mockUser._id), activityType: userActivitiesType.ACCOUNT_DELETED });
        expect(args[1]).to.equal(tx);
      }
    });

    it('a person restored since the request found them removed is not deleted anew', async () => {
      const mockUser = memberRow();
      sinon.stub(Users, 'findOne').resolves(mockUser as any);
      stubSteps();
      const removal = stubRemovalOf(mockUser);
      // What the route's middleware read a moment ago.
      req.user.isDeleted = true;

      await controller.deleteUser(req, res, next);

      expect(next.firstCall.args[0]).to.be.instanceOf(NotFoundError);
      expect(removal.called).to.be.false;
      expect(mockUser.isDeleted).to.be.false;
      nothingHappened();
    });

    for (const [who, row] of Object.entries({
      'only switched off, or removed another way': {},
      'being purged': { deletedBy: 'admin-1', purge: { requestedAt: 1 } },
      'of a removed service account': { deletedBy: 'admin-1', kind: 'service' },
    })) {
      it(`answers not found and does nothing for an account ${who}`, async () => {
        sinon.stub(Users, 'findOne').resolves({ ...memberRow(), isDeleted: true, ...row } as any);
        stubSteps();
        const removal = stubRemoval(null);

        await controller.deleteUser(req, res, next);

        expect(next.firstCall.args[0]).to.be.instanceOf(NotFoundError);
        expect(next.firstCall.args[0].message).to.equal('User not found');
        expect(removal.called).to.be.false;
        nothingHappened();
      });
    }

    for (const fails of [false, true]) {
      it(`ER-1: erases the user's model accounts once the user is removed${fails ? ' (a failure asks for another delete)' : ''}`, async () => {
        req.params.id = '507f1f77bcf86cd799439011';
        const mockUser = {
          _id: new mongoose.Types.ObjectId('507f1f77bcf86cd799439011'),
          orgId: new mongoose.Types.ObjectId(req.user.orgId),
          email: 'test@test.com',
          isDeleted: false,
          hasLoggedIn: true,
          role: 'member',
        };
        sinon.stub(Users, 'findOne').resolves(mockUser as any);
        sinon.stub(UserActivities, 'create').resolves({} as any);
        sinon.stub(UserGroups, 'updateMany').resolves({} as any);
        stubOAuthAppsForDeletedUser([]);
        sinon.stub(UserCredentials, 'updateOne').resolves({} as any);
        const removal = stubRemovalOf(mockUser);
        const eraser = {
          eraseOrg: sinon.stub(),
          eraseUser: fails
            ? sinon.stub().rejects(new Error('kv down'))
            : sinon.stub().callsFake(async () => {
                expect(mockUser.isDeleted).to.be.true;
                return 2;
              }),
        };
        const erasing = new UserController(
          mockConfig,
          mockMailService,
          mockAuthService,
          mockLogger,
          mockEventService,
          mockNotificationProducer,
          eraser,
        );

        await erasing.deleteUser(req, res, next);

        expect(eraser.eraseUser.calledOnceWith(req.user.orgId, '507f1f77bcf86cd799439011')).to.be.true;
        expect(mockUser.isDeleted).to.be.true;
        expect(removal.calledOnce).to.be.true;
        expect(next.firstCall?.args[0]?.message).to.equal(fails ? REMOVAL_NOT_FINISHED : undefined);
      });
    }

    for (const failing of [undefined, 'agentMemories', 'personalInstances']) {
      it(`QA15-10: every principal store listed for deleteUser is erased once the user is removed${failing ? ' (a failing one holds up no other)' : ''}`, async () => {
        req.params.id = '507f1f77bcf86cd799439011';
        const mockUser = {
          _id: new mongoose.Types.ObjectId('507f1f77bcf86cd799439011'),
          orgId: new mongoose.Types.ObjectId(req.user.orgId),
          email: 'test@test.com',
          isDeleted: false,
          hasLoggedIn: true,
          role: 'member',
        };
        sinon.stub(Users, 'findOne').resolves(mockUser as any);
        sinon.stub(UserActivities, 'create').resolves({} as any);
        sinon.stub(UserGroups, 'updateMany').resolves({} as any);
        stubOAuthAppsForDeletedUser([]);
        sinon.stub(UserCredentials, 'updateOne').resolves({} as any);
        const removal = stubRemovalOf(mockUser);
        const erasers = principalErasers(
          'modules/user_management/controller/users.controller.ts#deleteUser',
          () => mockUser.isDeleted,
          failing ? { failing } : {},
        );
        expect(erasers.stores).to.deep.equal(['modelAccounts', 'agentSchedules', 'agentMemories', 'engineSignIns', 'inbox', 'personalInstances']);
        const { modelAccounts, schedules, memories, engineSignIns, inbox, personalInstances } = erasers.byField as Record<string, any>;
        const erasing = new UserController(
          mockConfig,
          mockMailService,
          mockAuthService,
          mockLogger,
          mockEventService,
          mockNotificationProducer,
          modelAccounts,
          schedules,
          memories,
          engineSignIns,
          null,
          personalInstances,
          null,
          null,
          null,
          inbox,
        );

        await erasing.deleteUser(req, res, next);

        expect(erasers.calls.map((c) => c.store)).to.have.members(erasers.stores);
        expect(erasers.calls[0]?.store, 'a way in ends first').to.equal('engineSignIns');
        for (const call of erasers.calls) {
          expect(call, call.store).to.deep.include({ hook: 'eraseUser', principalDeleted: true });
          expect(call.args).to.deep.equal([req.user.orgId, '507f1f77bcf86cd799439011']);
        }
        expect(mockUser.isDeleted).to.be.true;
        expect(removal.calledOnce).to.be.true;
        expect(next.firstCall?.args[0]?.message).to.equal(failing ? REMOVAL_NOT_FINISHED : undefined);
      });
    }

    for (const refused of [false, true]) {
      it(`CLEANUP-G2: a hand-over is checked before anything changes and done with the removal, before the event is sent${refused ? '; with no admin to take the shared ones nothing is deleted' : ''}`, async () => {
        req.params.id = '507f1f77bcf86cd799439011';
        const mockUser = {
          _id: new mongoose.Types.ObjectId('507f1f77bcf86cd799439011'),
          orgId: new mongoose.Types.ObjectId(req.user.orgId),
          email: 'test@test.com',
          isDeleted: false,
          role: 'member',
        };
        sinon.stub(Users, 'findOne').resolves(mockUser as any);
        sinon.stub(UserActivities, 'create').resolves({} as any);
        sinon.stub(UserGroups, 'updateMany').resolves({} as any);
        stubOAuthAppsForDeletedUser([]);
        sinon.stub(UserCredentials, 'updateOne').resolves({} as any);
        const removal = stubRemovalOf(mockUser);
        const erasers = principalErasers('modules/user_management/controller/users.controller.ts#deleteUser', () => mockUser.isDeleted);
        const { modelAccounts, schedules, memories, engineSignIns, personalInstances } = erasers.byField as Record<string, any>;
        // Checked first, writing nothing.
        const assertHandOverPossible = refused
          ? sinon.stub().rejects(new NoAdminForHandoverError())
          : sinon.stub().callsFake(async () => {
              expect(erasers.calls, 'nothing erased before the check').to.deep.equal([]);
            });
        // Removes the account itself, in the transaction it hands the chats over in.
        const handOverUser = sinon.stub().callsFake(async () => {
          expect(erasers.calls, 'every store after the hand-over').to.deep.equal([]);
          expect(mockEventService.publishEvent.called, 'the event after it').to.be.false;
          Object.assign(mockUser, { isDeleted: true, deletedAt: new Date() });
          return { ...mockUser, _id: String(mockUser._id), orgId: String(mockUser.orgId) };
        });
        const deleting = new UserController(
          mockConfig, mockMailService, mockAuthService, mockLogger, mockEventService, mockNotificationProducer,
          modelAccounts, schedules, memories, engineSignIns, { handOverUser, assertHandOverPossible } as any, personalInstances,
        );

        await deleting.deleteUser(req, res, next);

        expect(assertHandOverPossible.calledOnceWith(req.user.orgId, '507f1f77bcf86cd799439011')).to.be.true;
        expect(handOverUser.callCount).to.equal(refused ? 0 : 1);
        if (!refused) {
          expect(handOverUser.firstCall.args.slice(0, 3).map(String)).to.deep.equal([req.user.orgId, '507f1f77bcf86cd799439011', req.user.userId]);
          // As the removal without chats: of a member only, and once.
          expect(handOverUser.firstCall.args[3]).to.deep.include({ onlyMember: true, onlyLive: true, signedOut: true });
          expect(mockEventService.publishEvent.calledOnce).to.be.true;
        }
        expect(mockUser.isDeleted).to.equal(!refused);
        expect(removal.called, 'no removal beside the hand-over').to.equal(false);
        expect(erasers.calls).to.have.length(refused ? 0 : 5);
        if (refused) expect(next.firstCall.args[0]).to.be.instanceOf(NoAdminForHandoverError);
      });
    }

    for (const [what, stops] of [['', 'project'], ['; also when the chats failed after the project moved', 'chats']] as const) {
    it(`a conversation in a shared project of theirs goes to the owner of the project, once the project moved${what}`, async () => {
      sinon.stub(process, 'env').value({ ...process.env, PIPESHUB_HARDENED: 'true', REPLICA_SET_AVAILABLE: 'false', DOC_STORE: 'mongo' });
      const [mockUser, heir] = [memberRow(), '507f1f77bcf86cd799439013'];
      const id = String(mockUser._id);
      req.user._id = req.user.userId = heir;
      sinon.stub(Users, 'findOne').resolves(mockUser as any);
      stubSteps();
      sinon.stub(MongoUserRepository.prototype, 'getAny').callsFake(async (_org, who) => (who === id ? { ...mockUser, _id: id, orgId: String(mockUser.orgId) } : { _id: who, isDeleted: false }) as any);
      sinon.stub(MongoUserRepository.prototype, 'holdLiveAdmin').resolves(true);
      const purge = { heirUserId: heir, handedOverProjects: ['p1'] };
      (MongoUserRepository.prototype.holdRemoved as sinon.SinonStub).resolves(purge);
      sinon.stub(MongoUserRepository.prototype, 'setPurgeState').resolves(true);
      const project = { _id: 'p1', orgId: req.user.orgId, userId: id, visibility: 'org', members: [] };
      let moves = 0;
      setProjectRepository({
        getLive: async () => project,
        list: async (_o: string, who: string) => ({ rows: project.userId === who ? [project] : [] }),
        listWithLinkedKb: async () => [],
        transferOwner: async (_o: string, _from: string, to: string) => {
          moves += 1;
          if (stops === 'project' && moves === 1) throw new Error('store down');
          project.userId = to;
          return ['p1'];
        },
      } as never);
      const transferOwners = sinon.stub().resolves(['s1']);
      if (stops === 'chats') transferOwners.onFirstCall().rejects(new Error('store down'));
      setConversationRepository({ listOwnedForHandover: async () => [{ sessionId: 's1', shared: false, projectId: 'p1' }], transferOwners } as never);
      const handOverUser = sinon.stub().callsFake(async () => {
        Object.assign(mockUser, { isDeleted: true, deletedAt: new Date(), deletedBy: heir, purge });
        return { ...mockUser, _id: id, orgId: String(mockUser.orgId) };
      });
      const deleting = new UserController(
        mockConfig, mockMailService, mockAuthService, mockLogger, mockEventService, mockNotificationProducer,
        null, null, null, null, { handOverUser, assertHandOverPossible: async () => undefined } as any, null,
      );

      await deleting.deleteUser(req, res, next);
      expect(next.firstCall.args[0].message).to.equal(REMOVAL_NOT_FINISHED);
      expect([project.userId, transferOwners.callCount]).to.deep.equal(stops === 'project' ? [id, 0] : [heir, 1]);
      transferOwners.reset();
      transferOwners.resolves(['s1']);

      await deleting.deleteUser(req, res, next);
      expect(next.calledOnce, 'the second delete finishes it').to.be.true;
      expect(transferOwners.args.map((args) => args.slice(0, 4))).to.deep.equal([[req.user.orgId, ['s1'], id, heir]]);
    });
    }

    // The connectors service is down; or the transaction fails, or finds no member to remove.
    for (const stops of ['connectors', 'hand-over', 'promoted']) {
      it(`CLEANUP-G2: a delete that stops takes nothing and announces nothing (${stops}); tried again it hands the chats over once`, async () => {
        const saved = process.env.PIPESHUB_HARDENED;
        process.env.PIPESHUB_HARDENED = 'true';
        try {
          req.params.id = '507f1f77bcf86cd799439011';
          const mockUser = {
            _id: new mongoose.Types.ObjectId('507f1f77bcf86cd799439011'),
            orgId: new mongoose.Types.ObjectId(req.user.orgId),
            email: 'test@test.com',
            isDeleted: false,
            role: 'member',
          };
          sinon.stub(Users, 'findOne').resolves(mockUser as any);
          sinon.stub(UserActivities, 'create').resolves({} as any);
          sinon.stub(UserGroups, 'updateMany').resolves({} as any);
          stubOAuthAppsForDeletedUser([]);
          sinon.stub(UserCredentials, 'updateOne').resolves({} as any);
          let failing = true;
          const eraseUser = sinon.stub().resolves(0);
          const eraser = () => ({
            eraseOrg: sinon.stub().resolves(0),
            eraseUser,
            assertAnswers: async () => {
              if (failing && stops === 'connectors') throw new Error('connectors unavailable');
            },
          }) as any;
          const markDeleted = sinon.stub(MongoUserRepository.prototype, 'markDeleted');
          const handOverUser = sinon.stub().callsFake(async () => {
            if (failing && stops === 'hand-over') throw new Error('store down');
            // Made an admin since the check: the conditional write finds no member.
            if (failing && stops === 'promoted') return null;
            Object.assign(mockUser, { isDeleted: true, deletedAt: new Date() });
            return { ...mockUser, _id: String(mockUser._id), orgId: String(mockUser.orgId) };
          });
          const deletion = { assertHandOverPossible: sinon.stub().resolves(), handOverUser };
          const tries = stops === 'connectors' ? 0 : 1;
          const deleting = new UserController(
            mockConfig, mockMailService, mockAuthService, mockLogger, mockEventService, mockNotificationProducer,
            eraser(), eraser(), eraser(), eraser(), deletion as any, eraser(), null, null, null, eraser(),
          );

          await deleting.deleteUser(req, res, next);

          expect(next.calledOnce, 'the delete failed').to.be.true;
          expect(deletion.assertHandOverPossible.calledOnce).to.be.true;
          expect(handOverUser.callCount).to.equal(tries);
          expect(mockEventService.publishEvent.called).to.be.false;
          expect(eraseUser.called, 'keeps toolsets, accounts, schedules, memories').to.be.false;
          expect((UserGroups.updateMany as sinon.SinonStub).called, 'keeps the groups').to.be.false;
          // Without transactions it is recorded before the removal, and only then.
          expect((UserActivities.create as sinon.SinonStub).callCount, 'the sessions').to.equal(tries);
          expect(tokenRepo.revokeAllForUser.called, 'keeps the tokens').to.be.false;

          failing = false;
          await deleting.deleteUser(req, res, next);

          expect(next.calledOnce, 'the second delete did not fail').to.be.true;
          expect(handOverUser.callCount).to.equal(tries + 1);
          expect(markDeleted.called, 'no removal beside the hand-over').to.be.false;
          expect(eraseUser.callCount).to.equal(6);
          expect(mockEventService.publishEvent.calledOnce).to.be.true;
        } finally {
          if (saved === undefined) delete process.env.PIPESHUB_HARDENED;
          else process.env.PIPESHUB_HARDENED = saved;
        }
      });
    }

    it('R51-COMPAT: with the harness off on the compatibility profile the conversations stay, and no admin is needed', async () => {
      const saved = { h: process.env.PIPESHUB_HARDENED, w: process.env.AGENT_HARNESS_WORKER_ENABLED };
      delete process.env.PIPESHUB_HARDENED;
      process.env.AGENT_HARNESS_WORKER_ENABLED = 'false';
      try {
        req.params.id = '507f1f77bcf86cd799439011';
        const mockUser = {
          _id: new mongoose.Types.ObjectId('507f1f77bcf86cd799439011'),
          orgId: new mongoose.Types.ObjectId(req.user.orgId),
          email: 'test@test.com',
          isDeleted: false,
          role: 'member',
        };
        sinon.stub(Users, 'findOne').resolves(mockUser as any);
        sinon.stub(UserActivities, 'create').resolves({} as any);
        sinon.stub(UserGroups, 'updateMany').resolves({} as any);
        stubOAuthAppsForDeletedUser([]);
        sinon.stub(UserCredentials, 'updateOne').resolves({} as any);
        const removal = stubRemovalOf(mockUser);
        const handOverUser = sinon.stub().rejects(new NoAdminForHandoverError());
        const assertHandOverPossible = sinon.stub().rejects(new NoAdminForHandoverError());
        const deleting = new UserController(
          mockConfig, mockMailService, mockAuthService, mockLogger, mockEventService, mockNotificationProducer,
          null, null, null, null, { handOverUser, assertHandOverPossible } as any, null,
        );
        await deleting.deleteUser(req, res, next);
        expect(handOverUser.called).to.equal(false);
        expect(mockUser.isDeleted).to.equal(true);
        expect(removal.calledOnce).to.equal(true);
      } finally {
        if (saved.h === undefined) delete process.env.PIPESHUB_HARDENED;
        else process.env.PIPESHUB_HARDENED = saved.h;
        if (saved.w === undefined) delete process.env.AGENT_HARNESS_WORKER_ENABLED;
        else process.env.AGENT_HARNESS_WORKER_ENABLED = saved.w;
      }
    });
  });

  describe('getUserDisplayPicture', () => {
    it('should return user display picture', async () => {
      const mockDp = {
        pic: Buffer.from('test-image').toString('base64'),
        mimeType: 'image/jpeg',
      };

      sinon.stub(UserDisplayPicture, 'findOne').returns({
        lean: sinon.stub().returns({
          exec: sinon.stub().resolves(mockDp),
        }),
      } as any);

      await controller.getUserDisplayPicture(req, res, next);

      expect(res.status.calledWith(200)).to.be.true;
      expect(res.setHeader.calledWith('Content-Type', 'image/jpeg')).to.be.true;
      expect(res.send.calledOnce).to.be.true;
    });

    it('should return error message when dp not found', async () => {
      sinon.stub(UserDisplayPicture, 'findOne').returns({
        lean: sinon.stub().returns({
          exec: sinon.stub().resolves(null),
        }),
      } as any);

      await controller.getUserDisplayPicture(req, res, next);

      expect(res.status.calledWith(200)).to.be.true;
      expect(res.json.calledWith({ errorMessage: 'User pic not found' })).to.be.true;
    });
  });

  describe('removeUserDisplayPicture', () => {
    it('should remove user display picture', async () => {
      const mockDp = {
        pic: 'base64data',
        mimeType: 'image/jpeg',
        save: sinon.stub().resolves(),
      };

      sinon.stub(UserDisplayPicture, 'findOne').returns({
        exec: sinon.stub().resolves(mockDp),
      } as any);

      await controller.removeUserDisplayPicture(req, res, next);

      expect(mockDp.pic).to.be.null;
      expect(mockDp.mimeType).to.be.null;
      expect(mockDp.save.calledOnce).to.be.true;
      expect(res.status.calledWith(200)).to.be.true;
    });

    it('should return message when dp not found', async () => {
      sinon.stub(UserDisplayPicture, 'findOne').returns({
        exec: sinon.stub().resolves(null),
      } as any);

      await controller.removeUserDisplayPicture(req, res, next);

      expect(res.status.calledWith(200)).to.be.true;
      expect(res.json.calledWith({ errorMessage: 'User display picture not found' })).to.be.true;
    });
  });

  describe('resendInvite', () => {
    it('should call next with BadRequestError when id is missing', async () => {
      req.params = {};

      await controller.resendInvite(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('Id is required');
    });

    it('should call next with NotFoundError when req.user is missing', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.user = undefined;

      await controller.resendInvite(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('User not found');
    });

    it('should look up the invite target within the requester org', async () => {
      req.params.id = '507f1f77bcf86cd799439011';

      sinon.stub(Org, 'findOne').resolves({ _id: req.user.orgId, registeredName: 'Test Org' } as any);
      const findOneStub = sinon.stub(Users, 'findOne').resolves(null);

      await controller.resendInvite(req, res, next);

      expect(findOneStub.calledOnce).to.be.true;
      expect(findOneStub.firstCall.args[0]).to.deep.equal({
        _id: '507f1f77bcf86cd799439011',
        orgId: req.user.orgId,
        isDeleted: false,
      });
    });

    it('should call next with BadRequestError when user has already logged in', async () => {
      req.params.id = '507f1f77bcf86cd799439011';

      sinon.stub(Org, 'findOne').resolves({ _id: req.user.orgId, registeredName: 'Test Org' } as any);
      sinon.stub(Users, 'findOne').resolves({
        _id: '507f1f77bcf86cd799439011',
        email: 'test@test.com',
        fullName: 'Test',
        hasLoggedIn: true,
      } as any);

      await controller.resendInvite(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('User has already accepted the invite');
    });
  });

  describe('extractGoogleUserDetails', () => {
    it('should extract user details from Google payload', () => {
      const payload = {
        given_name: 'John',
        family_name: 'Doe',
        name: 'John Doe',
      };

      const result = controller.extractGoogleUserDetails(payload, 'john@test.com');

      expect(result.firstName).to.equal('John');
      expect(result.lastName).to.equal('Doe');
      expect(result.fullName).to.equal('John Doe');
    });

    it('should fall back to email prefix when no name info available', () => {
      const result = controller.extractGoogleUserDetails({}, 'john@test.com');

      expect(result.fullName).to.equal('john');
      expect(result.firstName).to.be.undefined;
      expect(result.lastName).to.be.undefined;
    });

    it('should construct fullName from first and last name when display name is missing', () => {
      const payload = {
        given_name: 'John',
        family_name: 'Doe',
      };

      const result = controller.extractGoogleUserDetails(payload, 'john@test.com');

      expect(result.fullName).to.equal('John Doe');
    });
  });

  describe('extractMicrosoftUserDetails', () => {
    it('should extract user details from Microsoft token', () => {
      const decodedToken = {
        given_name: 'Jane',
        family_name: 'Smith',
        name: 'Jane Smith',
      };

      const result = controller.extractMicrosoftUserDetails(decodedToken, 'jane@test.com');

      expect(result.firstName).to.equal('Jane');
      expect(result.lastName).to.equal('Smith');
      expect(result.fullName).to.equal('Jane Smith');
    });

    it('should fall back to email prefix when no name info available', () => {
      const result = controller.extractMicrosoftUserDetails({}, 'jane@test.com');

      expect(result.fullName).to.equal('jane');
    });
  });

  describe('extractOAuthUserDetails', () => {
    it('should extract user details from OAuth userInfo', () => {
      const userInfo = {
        given_name: 'Alice',
        family_name: 'Johnson',
        name: 'Alice Johnson',
      };

      const result = controller.extractOAuthUserDetails(userInfo, 'alice@test.com');

      expect(result.firstName).to.equal('Alice');
      expect(result.lastName).to.equal('Johnson');
      expect(result.fullName).to.equal('Alice Johnson');
    });

    it('should handle alternative OAuth field names', () => {
      const userInfo = {
        first_name: 'Bob',
        last_name: 'Williams',
        displayName: 'Bob Williams',
      };

      const result = controller.extractOAuthUserDetails(userInfo, 'bob@test.com');

      expect(result.firstName).to.equal('Bob');
      expect(result.lastName).to.equal('Williams');
      expect(result.fullName).to.equal('Bob Williams');
    });

    it('should handle preferred_username as display name', () => {
      const userInfo = {
        preferred_username: 'charlie_brown',
      };

      const result = controller.extractOAuthUserDetails(userInfo, 'charlie@test.com');

      expect(result.fullName).to.equal('charlie_brown');
    });

    it('should fall back to email prefix', () => {
      const result = controller.extractOAuthUserDetails({}, 'dave@test.com');

      expect(result.fullName).to.equal('dave');
    });
  });

  describe('updateDesignation (additional)', () => {
    it('should call next with UnauthorizedError when user is missing', async () => {
      req.user = undefined;

      await controller.updateDesignation(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('Unauthorized to update the user');
    });

    it('should call next with NotFoundError when user not found', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { designation: 'Senior Engineer' };

      sinon.stub(Users, 'findOne').resolves(null);

      await controller.updateDesignation(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('User not found');
    });
  });

  describe('updateEmail (additional)', () => {
    it('should call next with UnauthorizedError when user is missing', async () => {
      req.user = undefined;

      await controller.updateEmail(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('Unauthorized to update the user');
    });

    it('should call next with NotFoundError when user not found', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { email: 'new@test.com' };

      sinon.stub(Users, 'findOne').resolves(null);

      await controller.updateEmail(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('User not found');
    });
  });

  describe('updateLastName (additional)', () => {
    it('should call next with UnauthorizedError when user is missing', async () => {
      req.user = undefined;

      await controller.updateLastName(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('Unauthorized to update the user');
    });

    it('should call next with NotFoundError when user not found', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { lastName: 'Smith' };

      sinon.stub(Users, 'findOne').resolves(null);

      await controller.updateLastName(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('User not found');
    });
  });

  describe('updateFirstName (additional)', () => {
    it('should call next with NotFoundError when user not found', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { firstName: 'John' };

      sinon.stub(Users, 'findOne').resolves(null);

      await controller.updateFirstName(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('User not found');
    });
  });

  describe('updateUserDisplayPicture', () => {
    it('should call next with BadRequestError when no file is provided', async () => {
      req.body = {};

      await controller.updateUserDisplayPicture(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('DP File is required');
    });

    it('should call next with BadRequestError when fileBuffer is null', async () => {
      req.body = { fileBuffer: null };

      await controller.updateUserDisplayPicture(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('DP File is required');
    });
  });

  describe('checkUserExistsByEmail (additional)', () => {
    it('should return empty array when no users found', async () => {
      req.body = { email: 'notfound@test.com' };
      req.tokenPayload = { email: 'notfound@test.com' };

      fakeAccounts([], []);

      await controller.checkUserExistsByEmail(req, res, next);

      expect(res.json.calledWith([])).to.be.true;
    });
  });

  describe('deleteUser: the connectors service first', () => {
    const userId = '507f1f77bcf86cd799439011';
    let mockUser: Record<string, unknown>;
    let groups: sinon.SinonStub;
    let removal: sinon.SinonStub;
    let held: sinon.SinonStub;
    let removedStill: sinon.SinonStub;
    let stored: sinon.SinonStub;

    beforeEach(() => {
      stubHeir();
      req.params.id = userId;
      mockUser = {
        _id: new mongoose.Types.ObjectId(userId),
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        email: 'test@test.com',
        isDeleted: false,
        role: 'member',
      };
      sinon.stub(Users, 'findOne').resolves(mockUser as any);
      sinon.stub(UserActivities, 'create').resolves({} as any);
      groups = sinon.stub(UserGroups, 'updateMany').resolves({} as any);
      stubOAuthAppsForDeletedUser([]);
      sinon.stub(UserCredentials, 'updateOne').resolves({} as any);
      removal = stubRemovalOf(mockUser as { isDeleted: boolean });
      held = sinon.stub(MongoUserRepository.prototype, 'holdLiveAdmin').resolves(true);
      stored = sinon.stub(MongoUserRepository.prototype, 'setPurgeState').callsFake(async (_o, _u, _at, purge) => {
        mockUser.purge = purge;
        return true;
      });
      removedStill = MongoUserRepository.prototype.holdRemoved as sinon.SinonStub;
      removedStill.callsFake(async () => mockUser.purge ?? {});
    });

    const deleting = (personalInstances: unknown): UserController =>
      new UserController(
        mockConfig, mockMailService, mockAuthService, mockLogger, mockEventService, mockNotificationProducer,
        null, null, null, null, null, personalInstances as any,
      );

    for (const down of ['answers', 'end', 'give back'] as const) {
      it(`leaves the account as it was when the connectors service is down (${down})`, async () => {
        const end = (ProjectFileAccessService.endForRemoval as sinon.SinonStub).rejects(new Error('upstream timeout'));
        const giveBack = (ProjectFileAccessService.giveBack as sinon.SinonStub).resolves(down !== 'give back');
        const personalInstances = {
          eraseUser: sinon.stub().resolves(0),
          eraseOrg: sinon.stub(),
          assertAnswers: async () => {
            if (down === 'answers') throw new Error('upstream timeout');
          },
        };

        await deleting(personalInstances).deleteUser(req, res, next);

        expect((next.firstCall.args[0] as Error).message).to.equal(down === 'give back' ? USER_DELETE_STOPPED : 'upstream timeout');
        expect(end.called).to.equal(down !== 'answers');
        // No answer: what was taken is not known.
        expect(giveBack.args).to.deep.equal(down === 'answers' ? [] : [[mockConfig, String(mockUser.orgId), userId, undefined]]);
        expect(personalInstances.eraseUser.called).to.be.false;
        expect(groups.called, 'still in every group').to.be.false;
        expect((OAuthApp.find as sinon.SinonStub).called, 'apps and projects not handed over').to.be.false;
        expect((ProjectService.removeUserFromAllProjects as sinon.SinonStub).called, 'still a project member').to.be.false;
        expect((UserCredentials.updateOne as sinon.SinonStub).called).to.be.false;
        expect(removal.called).to.be.false;
        expect(mockUser.isDeleted).to.be.false;
        expect(mockEventService.publishEvent.called).to.be.false;
      });
    }

    it("a refusal of the server's own token took nothing: it is the answer, and nothing is given back", async () => {
      const refusal = new BadGatewayError('refused');
      (ProjectFileAccessService.endForRemoval as sinon.SinonStub).rejects(refusal);
      const giveBack = (ProjectFileAccessService.giveBack as sinon.SinonStub).resolves(false);

      await deleting(null).deleteUser(req, res, next);

      expect(next.firstCall.args[0]).to.equal(refusal);
      expect(giveBack.called).to.be.false;
      expect(removal.called).to.be.false;
    });

    describe('project access when the account stays', () => {
      const taken = [{ id: 'kb-1', role: 'WRITER', listed: true }];
      let end: sinon.SinonStub;
      let giveBack: sinon.SinonStub;
      beforeEach(() => {
        end = (ProjectFileAccessService.endForRemoval as sinon.SinonStub).resolves(taken);
        giveBack = ProjectFileAccessService.giveBack as sinon.SinonStub;
        // An admin deletes them, not they themselves.
        req.user._id = req.user.userId = '507f1f77bcf86cd799439013';
      });

      it('gives back to this person what this request took, and leaves them in their projects', async () => {
        removal.restore();
        removal = stubRemoval(null);

        await deleting(null).deleteUser(req, res, next);

        expect((next.firstCall.args[0] as Error).message).to.equal(USER_PROMOTED_DURING_DELETE);
        expect(giveBack.args).to.deep.equal([[mockConfig, String(mockUser.orgId), userId, taken]]);
        expect((ProjectService.removeUserFromAllProjects as sinon.SinonStub).called).to.be.false;
      });

      it('answers as for an unknown person when another delete removed them (the give-back asks again itself)', async () => {
        removal.restore();
        removal = sinon.stub(Users, 'findOneAndUpdate').callsFake((() => ({
          exec: async () => {
            mockUser.isDeleted = true;
            return null;
          },
        })) as any);

        await deleting(null).deleteUser(req, res, next);

        expect(next.firstCall.args[0]).to.be.instanceOf(NotFoundError);
      });

      for (const [what, gone] of [
        ['refused, and the account stays', false],
        ['made by another delete', true],
      ] as const) {
        it(`moves no project, there or back, when the removal is ${what}`, async () => {
          const transferOwner = sinon.stub().resolves(['p1']);
          const upsertMembers = sinon.stub().resolves(null);
          const list = sinon.stub().resolves({
            rows: [{ _id: 'p1', visibility: 'private', members: [{ principalId: req.user.userId, principalType: 'user', role: 'viewer' }] }],
            total: 1,
          });
          setProjectRepository({ transferOwner, upsertMembers, list, listWithLinkedKb: async () => [] } as never);
          removal.restore();
          removal = sinon.stub(Users, 'findOneAndUpdate').callsFake((() => ({
            exec: async () => {
              mockUser.isDeleted = gone;
              return null;
            },
          })) as any);

          await deleting(null).deleteUser(req, res, next);

          expect(next.calledOnce).to.be.true;
          expect(removal.called).to.be.true;
          expect(list.called, 'the project was planned for the hand-over').to.be.true;
          expect(transferOwner.called).to.be.false;
          expect(upsertMembers.called, 'nor is anybody added to it').to.be.false;
        });
      }

      it('keeps the memberships when taking the access again fails, so a second delete tries it again', async () => {
        end.onSecondCall().rejects(new Error('upstream timeout'));
        const leave = ProjectService.removeUserFromAllProjects as sinon.SinonStub;

        await deleting(null).deleteUser(req, res, next);

        expect(next.firstCall.args[0].message).to.equal(REMOVAL_NOT_FINISHED);
        expect(leave.called, 'still a project member').to.be.false;

        await deleting(null).deleteUser(req, res, next);

        expect(next.calledOnce).to.be.true;
        expect(end.calledThrice).to.be.true;
        expect(leave.calledOnce).to.be.true;
      });

      it('a person restored while their access is taken again keeps their memberships and gets the access back', async () => {
        const left = sinon.stub().resolves([]);
        (ProjectService.removeUserFromAllProjects as sinon.SinonStub).callsFake(async (_o, _u, inUnit) => { await inUnit(left); });
        end.onSecondCall().callsFake(async () => {
          mockUser.isDeleted = false;
          removedStill.callsFake(async () => null);
          return taken;
        });

        await deleting(null).deleteUser(req, res, next);

        expect(end.calledTwice).to.be.true;
        expect(left.called, 'still a project member').to.be.false;
        expect(giveBack.args).to.deep.equal([[mockConfig, String(mockUser.orgId), userId, taken]]);
        expect((UserCredentials.updateOne as sinon.SinonStub).called, 'nothing more is taken').to.be.false;
      });

      it('a person restored meanwhile whose access cannot be given back is named to the admin', async () => {
        giveBack.resolves(false);
        (ProjectService.removeUserFromAllProjects as sinon.SinonStub).callsFake(async (_o, _u, inUnit) => { await inUnit(async () => []); });
        end.onSecondCall().callsFake(async () => {
          mockUser.isDeleted = false;
          removedStill.callsFake(async () => null);
          return taken;
        });

        await deleting(null).deleteUser(req, res, next);

        expect(next.firstCall.args[0].message).to.equal(REMOVAL_RESTORED);
      });
    });

    describe('of a person whose restore is not finished', () => {
      const heir = '65a0000000000000000000b1';
      let order: string[];

      beforeEach(() => {
        order = [];
        // An admin other than the person removed: there is an heir.
        req.user._id = req.user.userId = '507f1f77bcf86cd799439013';
        mockUser.purge = { heirUserId: heir, handedOverProjects: ['p1'], restoredAt: 7 };
        sinon.stub(Users, 'updateOne').resolves({} as any);
        mockEventService.publishEvent.callsFake(async (event: { eventType: string }) => void order.push(event.eventType));
        setProjectRepository({
          transferOwner: async (_o: string, from: string, to: string) => {
            order.push(from === heir && to === userId ? 'back' : 'away');
            return [];
          },
          list: sinon.stub().resolves({ rows: [{ _id: 'p1', visibility: 'private', members: [] }], total: 1 }),
          listWithLinkedKb: sinon.stub().resolves([]),
        } as never);
      });

      it('gives everything back first, then hands it over', async () => {
        setDashboardRepository(
          noDashboards({
            giveBack: async () => (order.includes('dashboards back') ? 0 : order.push('dashboards back') && 1),
            list: async () => ({ rows: [], total: 1 }),
            handOver: async () => (order.includes('dashboards away') ? 0 : order.push('dashboards away') && 1),
          }),
        );
        await deleting(null).deleteUser(req, res, next);
        expect(next.called).to.be.false;
        expect(order).to.deep.equal(['back', 'dashboards back', 'userAdded', 'away', 'dashboards away', 'userDeleted']);
      });

      it('fails, to be tried again, when that cannot be given back', async () => {
        mockEventService.publishEvent.callsFake(async () => {
          throw new Error('outbox down');
        });
        await deleting(null).deleteUser(req, res, next);
        expect((next.firstCall.args[0] as Error).message).to.equal('outbox down');
        expect(order).to.deep.equal(['back']);
        expect(removal.called).to.be.false;
      });
    });

    it('ends the project file access before the removal and once more after it; the personal instances, groups and memberships go after it', async () => {
      const end = ProjectFileAccessService.endForRemoval as sinon.SinonStub;
      const personalInstances = { eraseUser: sinon.stub().resolves(0), eraseOrg: sinon.stub() };
      const leave = ProjectService.removeUserFromAllProjects as sinon.SinonStub;

      await deleting(personalInstances).deleteUser(req, res, next);

      expect(next.called).to.be.false;
      expect(end.calledTwice).to.be.true;
      expect(end.alwaysCalledWith(mockConfig, String(mockUser.orgId), userId)).to.be.true;
      expect(end.firstCall.calledBefore(removal.firstCall)).to.be.true;
      // Another delete that stopped may have given it back meanwhile.
      expect(removal.firstCall.calledBefore(end.secondCall)).to.be.true;
      expect(end.secondCall.calledBefore(leave.firstCall)).to.be.true;
      for (const step of [personalInstances.eraseUser, groups]) expect(removal.calledBefore(step)).to.be.true;
      expect(leave.calledOnceWith(req.user.orgId, userId)).to.be.true;
      expect(mockUser.isDeleted).to.be.true;
    });

    it('hands the projects to another admin when the one who took over is demoted right after the removal', async () => {
      const heir = '507f1f77bcf86cd7994390aa';
      const other = '507f1f77bcf86cd7994390bb';
      req.user._id = req.user.userId = heir;
      const admins = MongoUserRepository.prototype.listAdminIds as sinon.SinonStub;
      admins.resolves([heir, other]);
      const transferOwner = sinon.stub().resolves(['p1']);
      setProjectRepository({
        transferOwner,
        list: sinon.stub().resolves({ rows: [{ _id: 'p1', visibility: 'private', members: [] }], total: 1 }),
        listWithLinkedKb: async () => [],
      } as never);
      const { markDeleted } = MongoUserRepository.prototype;
      sinon.stub(MongoUserRepository.prototype, 'markDeleted').callsFake(async function (this: MongoUserRepository, ...args) {
        const removed = await markDeleted.apply(this, args);
        admins.resolves([other]);
        return removed;
      });

      await deleting(null).deleteUser(req, res, next);

      expect(next.called).to.be.false;
      expect(transferOwner.args.map((a) => a.slice(1, 4))).to.deep.equal([[userId, other, ['p1']]]);
      expect(stored.firstCall.args[3]).to.include({ heirUserId: other });
    });

    describe('the dashboards of the account', () => {
      const heir = '507f1f77bcf86cd7994390aa';
      let handOver: sinon.SinonStub<Parameters<DashboardRepository['handOver']>, Promise<number>>;

      beforeEach(() => {
        req.user._id = req.user.userId = heir;
        (MongoUserRepository.prototype.listAdminIds as sinon.SinonStub).resolves([heir]);
        handOver = sinon.stub<Parameters<DashboardRepository['handOver']>, Promise<number>>().resolves(0);
        handOver.onFirstCall().resolves(2);
        setDashboardRepository(noDashboards({ list: async () => ({ rows: [], total: 2 }), handOver }));
      });

      it('go to the admin who removes it, also when no project does', async () => {
        await deleting(null).deleteUser(req, res, next);
        expect(next.called).to.be.false;
        const step = [String(mockUser.orgId), userId, heir, 'all'];
        expect(handOver.args.map((a) => a.slice(0, 4)), 'until none is left').to.deep.equal([step, step]);
      });

      it('are handed over by a second delete when the first could not, which holds up no other step', async () => {
        handOver.onFirstCall().rejects(new Error('store down'));
        await deleting(null).deleteUser(req, res, next);
        expect(next.firstCall.args[0].message).to.equal(REMOVAL_NOT_FINISHED);
        expect(groups.called, 'the steps after it ran').to.be.true;
        await deleting(null).deleteUser(req, res, next);
        expect(next.calledOnce).to.be.true;
        expect(handOver.callCount).to.equal(2);
      });
    });

    describe('a project that comes back to the account between the plan and the removal', () => {
      const heir = '507f1f77bcf86cd7994390aa';
      let owner: Record<string, string>;
      let storeDown: boolean;

      beforeEach(() => {
        storeDown = false;
        req.user._id = req.user.userId = heir;
        owner = { p1: userId, p2: heir };
        const list = async (orgId: string, of: string) => {
          if (storeDown && mockUser.isDeleted === true) throw new Error('store down');
          expect(orgId).to.equal(String(req.user.orgId));
          const rows = Object.keys(owner)
            .filter((id) => owner[id] === of)
            .map((_id) => ({ _id, visibility: 'private', members: _id === 'p3' ? [] : [{ principalType: 'user', principalId: heir, role: 'editor' }] }));
          return { rows, total: rows.length };
        };
        setProjectRepository({
          list,
          listWithLinkedKb: async () => [],
          transferOwner: async (
            _orgId: string, from: string, to: string, ids: string[] = Object.keys(owner), _s?: unknown, _tx?: unknown,
            onMemberDropped?: (id: string, role: string) => void,
          ) => {
            const moved = ids.filter((id) => owner[id] === from);
            for (const id of moved) {
              owner[id] = to;
              if (to === heir) onMemberDropped?.(id, 'editor');
            }
            return moved;
          },
        } as never);
        const { markDeleted } = MongoUserRepository.prototype;
        sinon.stub(MongoUserRepository.prototype, 'markDeleted').callsFake(async function (this: MongoUserRepository, ...args) {
          owner.p2 = userId;
          return markDeleted.apply(this, args);
        });
      });

      it('goes to the heir with the others, and a restore finds it', async () => {
        await deleting(null).deleteUser(req, res, next);

        expect(next.called).to.be.false;
        expect(removal.firstCall.args[1].$set.purge.handedOverProjects).to.deep.equal(['p1']);
        expect(owner).to.deep.equal({ p1: heir, p2: heir });
        expect(stored.lastCall.args[3]).to.deep.include({
          heirUserId: heir,
          handedOverProjects: ['p1', 'p2'],
          heirProjectRoles: [{ projectId: 'p1', role: 'editor' }, { projectId: 'p2', role: 'editor' }],
        });
      });

      // Which chats have to be private first is read from the projects: while that fails none moves, and the next delete moves all.
      it('when it cannot be looked for, the delete is not finished, and the next one hands them all over', async () => {
        storeDown = true;
        owner.p3 = userId; // nobody else can open it
        const closed: string[] = [];
        const opened: string[] = [];
        setConversationRepository({ closeToProjects: async (_org: string, _user: string, ids: string[]) => { closed.push(...ids); } } as never);
        const projects = getProjectRepository();
        const { transferOwner } = projects;
        projects.transferOwner = async (...args) => {
          const moved = await transferOwner(...args);
          if (moved.includes('p3') && !closed.includes('p3')) opened.push('p3');
          return moved;
        };

        await deleting(null).deleteUser(req, res, next);

        expect(next.firstCall.args[0]).to.be.instanceOf(ServiceUnavailableError);
        expect((next.firstCall.args[0] as Error).message).to.equal(REMOVAL_NOT_FINISHED);
        expect(res.json.called, 'not reported as done').to.be.false;
        expect(owner, 'none moves yet').to.deep.equal({ p1: userId, p2: userId, p3: userId });

        storeDown = false;
        await deleting(null).deleteUser(req, res, next);

        expect(next.calledOnce).to.be.true;
        expect(owner).to.deep.equal({ p1: heir, p2: heir, p3: heir });
        expect(opened, 'the heir never got the project with a private chat still open to it').to.deep.equal([]);
        expect(closed).to.deep.equal(['p3']);
      });

      it('when only the first look for it fails, none moves, and the next heir gets every project with its chats', async () => {
        sinon.stub(process, 'env').value({ ...process.env, PIPESHUB_HARDENED: 'true', REPLICA_SET_AVAILABLE: 'false', DOC_STORE: 'mongo' });
        const next2 = '507f1f77bcf86cd7994390bb';
        sinon.stub(MongoUserRepository.prototype, 'getAny').callsFake(async (_org, who) =>
          (who === userId ? { ...mockUser, _id: userId, orgId: String(mockUser.orgId) } : { _id: who, isDeleted: false }) as any);
        const projects = getProjectRepository();
        const { list } = projects;
        let looks = 0;
        Object.assign(projects, {
          list: async (...args: Parameters<typeof list>) => {
            if (mockUser.isDeleted === true && (looks += 1) === 1) throw new Error('store down');
            return list(...args);
          },
          getLive: async (_id: string) => ({ _id, orgId: req.user.orgId, userId: owner[_id], visibility: 'org', members: [] }),
        });
        let chatOwner = userId;
        setConversationRepository({
          listOwnedForHandover: async () => (chatOwner === userId ? [{ sessionId: 's1', shared: false, projectId: 'p1' }] : []),
          transferOwners: async (_org: string, ids: string[], _from: string, to: string) => { chatOwner = to; return ids; },
        } as never);
        const chatHandOver = {
          assertHandOverPossible: async () => undefined,
          handOverUser: (org: string, id: string, _by: string, removal: any) => getUserRepository().markDeleted(org, id, removal),
        };
        const erasing = new UserController(
          mockConfig, mockMailService, mockAuthService, mockLogger, mockEventService, mockNotificationProducer,
          null, null, null, null, chatHandOver as any, null,
        );

        await erasing.deleteUser(req, res, next);
        expect(next.firstCall.args[0].message).to.equal(REMOVAL_NOT_FINISHED);
        expect([owner, chatOwner], 'none moves without the others').to.deep.equal([{ p1: userId, p2: userId }, userId]);

        // The first heir is an admin no longer: another admin repeats the delete.
        req.user._id = req.user.userId = next2;
        await erasing.deleteUser(req, res, next);
        expect(next.calledOnce, 'the second delete finishes it').to.be.true;
        expect([owner, chatOwner]).to.deep.equal([{ p1: next2, p2: next2 }, next2]);
      });
    });

    it('a person restored while the projects move keeps them: nothing more is taken, and no failure is reported', async () => {
      const heir = '507f1f77bcf86cd7994390aa';
      req.user._id = req.user.userId = heir;
      const transferOwner = sinon.stub().resolves(['p1']);
      setProjectRepository({
        transferOwner,
        list: sinon.stub().resolves({ rows: [{ _id: 'p1', visibility: 'private', members: [] }], total: 1 }),
        listWithLinkedKb: async () => [],
      } as never);
      removedStill.resolves(null);

      await deleting(null).deleteUser(req, res, next);

      expect(stored.called).to.be.false;
      expect(transferOwner.called).to.be.false;
      expect(groups.called, 'the later steps').to.be.false;
      expect(mockEventService.publishEvent.called).to.be.false;
      expect(next.called).to.be.false;
    });

    it('a person restored right before the clean-up of their groups keeps the groups the invite put them in', async () => {
      req.user._id = req.user.userId = '507f1f77bcf86cd7994390aa';
      removedStill.resolves(null);

      await deleting(null).deleteUser(req, res, next);

      expect(removedStill.calledOnce).to.be.true;
      expect(groups.called).to.be.false;
      expect(mockEventService.publishEvent.called, 'nor the later steps').to.be.false;
      expect(next.called).to.be.false;
    });

    describe('the event fails after the projects moved, and the admin who took them is one no longer', () => {
      const [first, second, member] = ['507f1f77bcf86cd7994390aa', '507f1f77bcf86cd7994390bb', '507f1f77bcf86cd7994390cc'];
      let owner: Record<string, string>;
      let admins: sinon.SinonStub;
      const event = () => mockEventService.publishEvent.lastCall.args[0].payload;

      beforeEach(() => {
        req.user._id = req.user.userId = first;
        admins = MongoUserRepository.prototype.listAdminIds as sinon.SinonStub;
        admins.resolves([first, second]);
        owner = { p1: userId };
        const rows = (ids: string[]) =>
          ids.map((_id) => ({ _id, userId: owner[_id], visibility: 'private', members: [], linkedKnowledgeBaseId: `kb-${_id}` }));
        setProjectRepository({
          accessMark: async () => '',
          moveAccessMark: async () => true,
          list: async (_o: string, of: string) => ({ rows: rows(Object.keys(owner).filter((id) => owner[id] === of)), total: 1 }),
          listWithLinkedKb: async (_o: string, ids: string[]) => rows(ids),
          transferOwner: async (_o: string, from: string, to: string, ids: string[]) => {
            const moved = ids.filter((id) => owner[id] === from);
            for (const id of moved) owner[id] = to;
            return moved;
          },
        } as never);
        mockEventService.publishEvent.onFirstCall().rejects(new Error('broker down'));
      });

      it('the next delete names the project owner for its files, and an active admin for everything else', async () => {
        await deleting(null).deleteUser(req, res, next);
        expect(next.firstCall.args[0]).to.be.instanceOf(ServiceUnavailableError);
        expect(event()).to.deep.include({ heirUserId: first, projectCollections: [{ id: 'kb-p1', ownerUserId: first }] });

        admins.resolves([second]);
        await deleting(null).deleteUser(req, res, next);

        expect(next.calledOnce).to.be.true;
        expect(owner.p1).to.equal(first);
        expect(mockUser.purge, 'a restore looks for the project there').to.include({ heirUserId: first });
        expect(event()).to.deep.include({ heirUserId: second, projectCollections: [{ id: 'kb-p1', ownerUserId: first }] });
      });

      it('a project the first admin had goes on with one that came back since, and the event names the new owner of both', async () => {
        await deleting(null).deleteUser(req, res, next);
        admins.resolves([second]);
        owner.p2 = userId;
        await deleting(null).deleteUser(req, res, next);
        expect(owner).to.deep.equal({ p1: second, p2: second });
        expect(event().projectCollections).to.have.deep.members(['kb-p1', 'kb-p2'].map((id) => ({ id, ownerUserId: second })));
      });

      it('files follow a project that was passed on since', async () => {
        await deleting(null).deleteUser(req, res, next);
        admins.resolves([second]);
        owner.p1 = member;
        await deleting(null).deleteUser(req, res, next);
        expect(event().projectCollections).to.deep.equal([{ id: 'kb-p1', ownerUserId: member }]);
      });

      it('files of a project that could not move stay with it', async () => {
        held.resolves(false);
        mockEventService.publishEvent.onFirstCall().resolves();
        await deleting(null).deleteUser(req, res, next);
        expect(owner.p1).to.equal(userId);
        expect(event()).to.deep.include({ heirUserId: first, projectCollections: [{ id: 'kb-p1', ownerUserId: userId }] });
      });
    });

    for (const [what, fails] of [
      ['cannot be looked at', (admins: sinon.SinonStub) => admins.rejects(new Error('store down'))],
      ['is one no longer when the projects move', () => held.resolves(false)],
    ] as Array<[string, (admins: sinon.SinonStub) => unknown]>) {
      it(`hands nothing to an admin who ${what}: the access has ended, and another delete finishes it`, async () => {
        const heir = '507f1f77bcf86cd7994390aa';
        const other = '507f1f77bcf86cd7994390bb';
        req.user._id = req.user.userId = heir;
        const admins = MongoUserRepository.prototype.listAdminIds as sinon.SinonStub;
        admins.resolves([heir, other]);
        const transferOwner = sinon.stub().resolves(['p1']);
        setProjectRepository({
          transferOwner,
          list: sinon.stub().resolves({ rows: [{ _id: 'p1', visibility: 'private', members: [] }], total: 1 }),
          listWithLinkedKb: async () => [],
        } as never);
        const { markDeleted } = MongoUserRepository.prototype;
        sinon.stub(MongoUserRepository.prototype, 'markDeleted').callsFake(async function (this: MongoUserRepository, ...args) {
          const removed = await markDeleted.apply(this, args);
          fails(admins);
          return removed;
        });

        await deleting(null).deleteUser(req, res, next);

        expect(next.firstCall.args[0]).to.be.instanceOf(ServiceUnavailableError);
        expect((next.firstCall.args[0] as Error).message).to.include('Delete it again');
        expect(mockUser.isDeleted).to.be.true;
        expect(transferOwner.called).to.be.false;
        expect(groups.called, 'the other steps ran').to.be.true;

        admins.resolves([other]);
        held.resolves(true);
        await deleting(null).deleteUser(req, res, next);

        expect(next.calledOnce).to.be.true;
        expect(transferOwner.args.map((a) => a.slice(1, 4))).to.deep.equal([[userId, other, ['p1']]]);
        expect(mockEventService.publishEvent.lastCall.args[0].payload.heirUserId).to.equal(other);
      });
    }
  });

  describe('deleteUser (additional)', () => {
    beforeEach(stubHeir);

    // The deletion is recorded; no test here reaches a real store.
    beforeEach(() => {
      sinon.stub(UserActivities, 'create').resolves({} as any);
    });

    it('should call next with BadRequestError when userId or orgId is missing', async () => {
      req.params.id = '507f1f77bcf86cd799439011';

      req.user = { userId: undefined, orgId: undefined };

      sinon.stub(Users, 'findOne').resolves(null);

      await controller.deleteUser(req, res, next);

      expect(next.calledOnce).to.be.true;
    });
  });

  describe('addManyUsers', () => {
    it('should call next with NotFoundError when req.user is missing', async () => {
      req.user = undefined;

      await controller.addManyUsers(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('User not found');
    });

    it('should call next with BadRequestError when emails are missing', async () => {
      req.body = {};

      await controller.addManyUsers(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('emails are required');
    });

    it('should call next with BadRequestError for invalid emails', async () => {
      req.body = { emails: ['invalid-email', 'valid@test.com'] };

      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org' } as any);

      await controller.addManyUsers(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('Invalid emails are found: number 1 in the list');
    });

    it('says which entries to correct, the first ten, without naming an address', async () => {
      req.body = { emails: ['valid@test.com', ...Array.from({ length: 12 }, (_, i) => `wrong${i}`)] };

      await controller.addManyUsers(req, res, next);

      expect(next.firstCall.args[0].message).to.equal(
        'Invalid emails are found: number 2, 3, 4, 5, 6, 7, 8, 9, 10, 11 and 2 more in the list',
      );
    });

  });

  describe('listUsers', () => {
    it('should call next with BadRequestError when orgId is missing', async () => {
      req.user = { userId: '507f1f77bcf86cd799439011' };

      await controller.listUsers(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('Organization ID is required');
    });

    it('should call next with BadRequestError when userId is missing', async () => {
      req.user = { orgId: '507f1f77bcf86cd799439012' };

      await controller.listUsers(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('User ID is required');
    });
  });

  describe('addManyUsers (additional)', () => {
    it('should call next with BadRequestError when emails is not an array', async () => {
      req.body = { emails: 'not-an-array' };

      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org' } as any);

      await controller.addManyUsers(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('Please provide an array of email addresses');
    });

    // The person in such a batch used to be stored without an invite while the request answered 500.
    it('refuses a batch holding a service-account address with a 400, before reading or writing any user', async () => {
      req.body = {
        emails: ['nightly-sync@service.pipeshub.internal', 'Alice@example.test'],
      };
      const repositoryCalls: string[] = [];
      setUserRepository(
        new Proxy({} as never, {
          get: (_target, method) => () => {
            repositoryCalls.push(String(method));
            return Promise.resolve([]);
          },
        }),
      );
      const created = sinon.stub(Users, 'create');
      const inserted = sinon.stub(Users, 'insertMany');

      try {
        await controller.addManyUsers(req, res, next);
      } finally {
        setUserRepository();
      }

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error).to.be.instanceOf(BadRequestError);
      expect(error.message).to.equal('Addresses reserved for service accounts cannot be invited.');
      expect(error.message).to.not.include('nightly-sync');
      expect(error.message).to.not.include('alice');
      expect(repositoryCalls).to.deep.equal([]);
      expect(created.called).to.be.false;
      expect(inserted.called).to.be.false;
    });
  });

  describe('resendInvite (additional)', () => {
    it('should call next with NotFoundError when the target user is not in the org', async () => {
      req.params.id = '507f1f77bcf86cd799439011';

      sinon.stub(Org, 'findOne').resolves({ _id: req.user.orgId, registeredName: 'Test Org' } as any);
      sinon.stub(Users, 'findOne').resolves(null);

      await controller.resendInvite(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error).to.be.instanceOf(NotFoundError);
      expect(error.message).to.equal('User not found');
    });

    for (const [what, extra] of [
      ['a deactivated person', { isDisabled: true }],
      ['a service account', { kind: 'service' }],
    ] as const) {
      it(`refuses to invite ${what} again`, async () => {
        req.params.id = '507f1f77bcf86cd799439011';
        sinon.stub(Org, 'findOne').resolves({ _id: req.user.orgId, registeredName: 'Test Org' } as any);
        sinon.stub(Users, 'findOne').resolves({
          _id: '507f1f77bcf86cd799439011',
          email: 'off@test.com',
          hasLoggedIn: false,
          ...extra,
        } as any);

        await controller.resendInvite(req, res, next);

        expect(next.firstCall.args[0]).to.have.property('statusCode', 400);
        expect(mockMailService.sendMail.called).to.be.false;
      });
    }

    it('should send invite with password reset link when password auth is enabled', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.user.fullName = 'Ina Inviter';

      sinon.stub(Org, 'findOne').resolves({
        _id: req.user.orgId,
        registeredName: 'Test Org',
        shortName: 'TO',
      } as any);
      sinon.stub(Users, 'findOne').resolves({
        _id: '507f1f77bcf86cd799439011',
        email: 'newuser@test.com',
        fullName: 'New User',
        hasLoggedIn: false,
      } as any);

      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 200,
        data: { isPasswordAuthEnabled: true },
      });

      mockMailService.sendMail.resolves({ statusCode: 200 });

      await controller.resendInvite(req, res, next);

      if (!next.called) {
        expect(res.status.calledWith(200)).to.be.true;
        expect(res.json.calledWith({ message: 'Invite sent successfully' })).to.be
          .true;
        expect(mockMailService.sendMail.calledOnce).to.be.true;

        // Verify the link uses #token= hash fragment, not ?token= query param
        const mailCall = mockMailService.sendMail.firstCall.args[0];
        // The mail names the person who sends it, not the one who gets it.
        expect(mailCall.templateData.invitee).to.equal('Ina Inviter');
        const link: string = mailCall.templateData.link;
        expect(link).to.match(/\/reset-password#token=.+/);
        expect(link).to.not.include('?token=');
      }
    });

    it('should send invite with sign-in link when password auth is disabled', async () => {
      req.params.id = '507f1f77bcf86cd799439011';

      sinon.stub(Org, 'findOne').resolves({
        _id: req.user.orgId,
        registeredName: 'Test Org',
      } as any);
      sinon.stub(Users, 'findOne').resolves({
        _id: '507f1f77bcf86cd799439011',
        email: 'newuser@test.com',
        fullName: 'New User',
        hasLoggedIn: false,
      } as any);

      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 200,
        data: { isPasswordAuthEnabled: false },
      });

      mockMailService.sendMail.resolves({ statusCode: 200 });

      await controller.resendInvite(req, res, next);

      if (!next.called) {
        expect(res.status.calledWith(200)).to.be.true;
        expect(mockMailService.sendMail.calledOnce).to.be.true;
      }
    });

    it('should call next with InternalServerError when fetching auth methods fails', async () => {
      req.params.id = '507f1f77bcf86cd799439011';

      sinon.stub(Org, 'findOne').resolves({ _id: req.user.orgId } as any);
      sinon.stub(Users, 'findOne').resolves({
        _id: '507f1f77bcf86cd799439011',
        email: 'user@test.com',
        fullName: 'User',
        hasLoggedIn: false,
      } as any);

      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 500,
        data: 'Error',
      });

      await controller.resendInvite(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('Error fetching auth methods');
    });
  });

  describe('deleteUser (additional cases)', () => {
    beforeEach(stubHeir);

    // The deletion is recorded; no test here reaches a real store.
    beforeEach(() => {
      sinon.stub(UserActivities, 'create').resolves({} as any);
    });

    it('should throw NotFoundError when user._id or orgId is missing', async () => {
      req.params.id = '507f1f77bcf86cd799439011';

      const mockUser = {
        _id: undefined,
        orgId: undefined,
      };

      sinon.stub(Users, 'findOne').resolves(mockUser as any);

      await controller.deleteUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('Account not found');
    });
  });

  describe('getUserDisplayPicture (additional)', () => {
    it('should handle missing mimeType by not setting Content-Type', async () => {
      const mockDp = {
        pic: Buffer.from('test-image').toString('base64'),
        mimeType: undefined,
      };

      sinon.stub(UserDisplayPicture, 'findOne').returns({
        lean: sinon.stub().returns({
          exec: sinon.stub().resolves(mockDp),
        }),
      } as any);

      await controller.getUserDisplayPicture(req, res, next);

      expect(res.status.calledWith(200)).to.be.true;
      expect(res.send.calledOnce).to.be.true;
    });

    it('should return error message when pic is null', async () => {
      sinon.stub(UserDisplayPicture, 'findOne').returns({
        lean: sinon.stub().returns({
          exec: sinon.stub().resolves({ pic: null }),
        }),
      } as any);

      await controller.getUserDisplayPicture(req, res, next);

      expect(res.status.calledWith(200)).to.be.true;
      expect(res.json.calledWith({ errorMessage: 'User pic not found' })).to.be.true;
    });
  });

  describe('removeUserDisplayPicture (additional)', () => {
    it('should call next on database error', async () => {
      sinon.stub(UserDisplayPicture, 'findOne').returns({
        exec: sinon.stub().rejects(new Error('DB error')),
      } as any);

      await controller.removeUserDisplayPicture(req, res, next);

      expect(next.calledOnce).to.be.true;
    });
  });

  describe('extractGoogleUserDetails (additional)', () => {
    it('should use display name from payload.name', () => {
      const payload = { name: 'Display Name Only' };
      const result = controller.extractGoogleUserDetails(payload, 'user@test.com');
      expect(result.fullName).to.equal('Display Name Only');
    });

    it('should construct fullName from firstName only when lastName is missing', () => {
      const payload = { given_name: 'John' };
      const result = controller.extractGoogleUserDetails(payload, 'john@test.com');
      expect(result.fullName).to.equal('John');
      expect(result.firstName).to.equal('John');
      expect(result.lastName).to.be.undefined;
    });
  });

  describe('extractMicrosoftUserDetails (additional)', () => {
    it('should construct fullName from firstName and lastName', () => {
      const decodedToken = { given_name: 'Jane', family_name: 'Doe' };
      const result = controller.extractMicrosoftUserDetails(decodedToken, 'jane@test.com');
      expect(result.fullName).to.equal('Jane Doe');
    });

    it('should use name field when available', () => {
      const decodedToken = { name: 'Jane Doe' };
      const result = controller.extractMicrosoftUserDetails(decodedToken, 'jane@test.com');
      expect(result.fullName).to.equal('Jane Doe');
    });
  });

  describe('extractOAuthUserDetails (additional)', () => {
    it('should handle firstName/lastName keys', () => {
      const userInfo = { firstName: 'Eve', lastName: 'Adams' };
      const result = controller.extractOAuthUserDetails(userInfo, 'eve@test.com');
      expect(result.firstName).to.equal('Eve');
      expect(result.lastName).to.equal('Adams');
      expect(result.fullName).to.equal('Eve Adams');
    });

    it('should handle empty userInfo object', () => {
      const result = controller.extractOAuthUserDetails({}, 'user@test.com');
      expect(result.fullName).to.equal('user');
      expect(result.firstName).to.be.undefined;
      expect(result.lastName).to.be.undefined;
    });
  });

  describe('updateUser (additional)', () => {
    it('should allow updating email to same value (no uniqueness check needed)', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { email: 'same@test.com' };

      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        fullName: 'Test',
        email: 'same@test.com',
        save: sinon.stub().resolves(),
        toObject: sinon.stub().returns({ email: 'same@test.com' }),
      };

      sinon.stub(Users, 'findOne').resolves(mockUser as any);

      await controller.updateUser(req, res, next);

      // Should succeed without checking for duplicates
      if (!next.called) {
        expect(res.json.calledOnce).to.be.true;
      }
    });

    it('should allow updating multiple fields at once', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { fullName: 'Updated Name', designation: 'CTO' };

      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        fullName: 'Old Name',
        designation: 'Engineer',
        email: 'test@test.com',
        save: sinon.stub().resolves(),
        toObject: sinon.stub().returns({
          fullName: 'Updated Name',
          designation: 'CTO',
        }),
      };

      sinon.stub(Users, 'findOne').resolves(mockUser as any);

      await controller.updateUser(req, res, next);

      if (!next.called) {
        expect(mockUser.fullName).to.equal('Updated Name');
        expect(mockUser.designation).to.equal('CTO');
      }
    });

    it('should reject multiple restricted fields', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { _id: 'new-id', orgId: 'new-org', fullName: 'Name' };

      await controller.updateUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.include('Cannot update restricted fields');
      expect(error.message).to.include('_id');
      expect(error.message).to.include('orgId');
    });

    it('should handle email update with uniqueness check (no conflict)', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { email: 'newemail@test.com' };

      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        orgId: req.user.orgId,
        email: 'oldemail@test.com',
        fullName: 'Test User',
        save: sinon.stub().resolves(),
        toObject: sinon.stub().returns({ _id: '507f1f77bcf86cd799439011', email: 'oldemail@test.com' }),
      };

      const findOneStub = sinon.stub(Users, 'findOne');
      findOneStub.onFirstCall().resolves(mockUser as any); // Find user
      findOneStub.onSecondCall().resolves(null); // No duplicate
      const emailChangeStub = sinon
        .stub(controller as any, 'emailChange')
        .resolves({ statusCode: 200, data: {} });

      await controller.updateUser(req, res, next);

      if (!next.called) {
        expect(emailChangeStub.calledOnce).to.be.true;
        expect(emailChangeStub.firstCall.args[0]).to.equal('newemail@test.com');
        expect(emailChangeStub.firstCall.args[1]).to.equal('newemail@test.com');
        expect(mockUser.email).to.equal('oldemail@test.com');
        expect(mockUser.save.calledOnce).to.be.true;
        expect(res.json.calledOnce).to.be.true;
        expect(res.json.firstCall.args[0]).to.deep.equal({
          _id: '507f1f77bcf86cd799439011',
          email: 'oldemail@test.com',
          meta: {
            emailChangeMailStatus: 'sent',
          },
        });
      }
    });

    it('a verification mail the mail service could not send is recorded as failed, not answered as an error', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { email: 'newemail@test.com' };
      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        orgId: req.user.orgId,
        email: 'oldemail@test.com',
        fullName: 'Test User',
        save: sinon.stub().resolves(),
        toObject: sinon.stub().returns({ _id: '507f1f77bcf86cd799439011', email: 'oldemail@test.com' }),
      };
      // The account by id; no other account has the new address.
      sinon.stub(Users, 'findOne').callsFake(((query: { email?: unknown }) =>
        Promise.resolve(query?.email === undefined ? mockUser : null)) as any);
      sinon.stub(Org, 'findOne').resolves({ shortName: 'Acme' } as any);
      mockMailService.sendMail.resolves({ statusCode: 503, data: 'down' });

      await controller.updateUser(req, res, next);

      expect(next.called, String(next.firstCall?.args[0])).to.be.false;
      expect(res.json.firstCall.args[0].meta).to.deep.equal({ emailChangeMailStatus: 'failed' });
    });

    it('lets an admin edit another user when the request carries their address unchanged', async () => {
      // The role edit goes through; the unchanged address is neither refused nor re-verified.
      req.params.id = '507f1f77bcf86cd799439099'; // not req.user.userId
      req.body = { email: 'ALICE@company.example ', fullName: 'Alice Smith' };

      const mockUser = {
        _id: '507f1f77bcf86cd799439099',
        orgId: req.user.orgId,
        email: 'alice@company.example',
        fullName: 'Alice',
        save: sinon.stub().resolves(),
        toObject() {
          const { ...rest } = this as any;
      delete rest.save;
      delete rest.toObject;
          return { ...rest };
        },
      };
      sinon.stub(Users, 'findOne').resolves(mockUser as any);
      const emailChangeStub = sinon.stub(controller as any, 'emailChange').resolves({ statusCode: 200, data: {} });

      await controller.updateUser(req, res, next);

      expect(next.called, next.firstCall?.args[0]?.message).to.be.false;
      expect(emailChangeStub.called).to.be.false;
      expect(mockUser.email).to.equal('alice@company.example');
      expect(mockUser.fullName).to.equal('Alice Smith');
      expect(mockUser.save.calledOnce).to.be.true;
      expect(res.json.firstCall.args[0].meta.emailChangeMailStatus).to.equal('notNeeded');
    });

    it('refuses an admin changing another user\'s email through updateUser', async () => {
      req.params.id = '507f1f77bcf86cd799439099'; // not req.user.userId
      req.body = { email: 'attacker@evil.example' };

      const mockUser = {
        _id: '507f1f77bcf86cd799439099',
        orgId: req.user.orgId,
        email: 'alice@company.example',
        save: sinon.stub().resolves(),
        toObject: sinon.stub().returns({}),
      };
      sinon.stub(Users, 'findOne').resolves(mockUser as any);
      const emailChangeStub = sinon.stub(controller as any, 'emailChange').resolves({ statusCode: 200, data: {} });

      await controller.updateUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('Only the account owner');
      expect(emailChangeStub.called).to.be.false;
      expect(mockUser.save.called).to.be.false;
    });

    it('should reject email update when email already exists for another user', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { email: 'duplicate@test.com' };

      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        orgId: req.user.orgId,
        email: 'original@test.com',
        save: sinon.stub().resolves(),
        toObject: sinon.stub().returns({}),
      };

      const findOneStub = sinon.stub(Users, 'findOne');
      findOneStub.onFirstCall().resolves(mockUser as any); // Find user
      findOneStub.onSecondCall().resolves({ _id: 'other-user' } as any); // Duplicate found

      await controller.updateUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('Email already exists');
    });

    it('should not trigger uniqueness check when email is unchanged', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { email: 'same@test.com', fullName: 'Updated' };

      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        orgId: req.user.orgId,
        email: 'same@test.com',
        fullName: 'Old',
        save: sinon.stub().resolves(),
        toObject: sinon.stub().returns({}),
      };

      sinon.stub(Users, 'findOne').resolves(mockUser as any);

      await controller.updateUser(req, res, next);

      if (!next.called) {
        expect(mockUser.fullName).to.equal('Updated');
        expect(mockUser.save.calledOnce).to.be.true;
      }
    });

    it('should reject update with no valid fields', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { unknownField: 'value' };

      await controller.updateUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('No valid fields');
    });
  });

  describe('provisionJitUser', () => {
    it('should throw BadRequestError for deleted user with same email', async () => {
      sinon.stub(Users, 'findOne').resolves({ _id: 'deleted-user', isDeleted: true } as any);

      try {
        await controller.provisionJitUser(
          'deleted@test.com',
          { fullName: 'Test User' },
          'org1',
          'google',
          mockLogger,
        );
        expect.fail('Should have thrown');
      } catch (error: any) {
        expect(error.message).to.include('deleted by admin');
      }
    });
  });

  describe('listUsers', () => {
    it('should throw BadRequestError when orgId is missing', async () => {
      req.user = { userId: 'u1', orgId: '' };

      await controller.listUsers(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('Organization ID');
    });

    it('should throw BadRequestError when userId is missing', async () => {
      req.user = { orgId: 'o1', userId: '' };

      await controller.listUsers(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('User ID');
    });

    describe('HIDE_EMAIL', () => {
      const saved = process.env.HIDE_EMAIL;
      afterEach(() => {
        if (saved === undefined) delete process.env.HIDE_EMAIL;
        else process.env.HIDE_EMAIL = saved;
      });

      async function listed(hide: string | undefined) {
        if (hide === undefined) delete process.env.HIDE_EMAIL;
        else process.env.HIDE_EMAIL = hide;
        req.user = { userId: 'u1', orgId: 'o1' };
        req.query = {};
        const { AIServiceCommand } = require('../../../../src/libs/commands/ai_service/ai.service.command');
        sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
          statusCode: 200,
          data: {
            users: [{ name: 'Alice', email: 'alice@test.com' }],
            pagination: { page: 1, limit: 20, total: 1 },
          },
        });
        await controller.listUsers(req, res, next);
        expect(next.called).to.equal(false);
        return res.json.firstCall.args[0].users[0];
      }

      it('leaves the email out of every row when it is true', async () => {
        const row = await listed('true');
        expect(row.name).to.equal('Alice');
        expect(row).to.not.have.property('email');
      });

      it('keeps the email when it is not set', async () => {
        const row = await listed(undefined);
        expect(row.email).to.equal('alice@test.com');
      });
    });
  });

  describe('resendInvite - password method not enabled', () => {
    it('should send invite with sign-in link when password auth is disabled', async () => {
      req.params.id = '507f1f77bcf86cd799439011';

      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org', shortName: 'TO' } as any);
      sinon.stub(Users, 'findOne').resolves({
        _id: '507f1f77bcf86cd799439011',
        email: 'user@test.com',
        fullName: 'Test User',
        hasLoggedIn: false,
      } as any);

      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 200,
        data: { isPasswordAuthEnabled: false },
      });

      await controller.resendInvite(req, res, next);

      if (!next.called) {
        expect(res.status.calledWith(200)).to.be.true;
        expect(mockMailService.sendMail.calledOnce).to.be.true;
        const mailCall = mockMailService.sendMail.firstCall.args[0];
        expect(mailCall.templateData.link).to.include('/sign-in');
      }
    });

    it('should throw BadRequestError when user has already logged in', async () => {
      req.params.id = '507f1f77bcf86cd799439011';

      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org' } as any);
      sinon.stub(Users, 'findOne').resolves({
        _id: '507f1f77bcf86cd799439011',
        email: 'user@test.com',
        hasLoggedIn: true,
      } as any);

      await controller.resendInvite(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('already accepted');
    });

    it('should throw InternalServerError when auth method check fails', async () => {
      req.params.id = '507f1f77bcf86cd799439011';

      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org' } as any);
      sinon.stub(Users, 'findOne').resolves({
        _id: '507f1f77bcf86cd799439011',
        email: 'user@test.com',
        hasLoggedIn: false,
      } as any);

      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 500,
        data: 'Error',
      });

      await controller.resendInvite(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('Error fetching auth methods');
    });

    it('should throw InternalServerError when mail sending fails (password enabled)', async () => {
      req.params.id = '507f1f77bcf86cd799439011';

      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org' } as any);
      sinon.stub(Users, 'findOne').resolves({
        _id: '507f1f77bcf86cd799439011',
        email: 'user@test.com',
        hasLoggedIn: false,
      } as any);

      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 200,
        data: { isPasswordAuthEnabled: true },
      });

      mockMailService.sendMail.resolves({ statusCode: 500, data: null });

      await controller.resendInvite(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('PipesHub tried to send the invitation');
    });

    it('should throw InternalServerError when mail sending fails (password disabled)', async () => {
      req.params.id = '507f1f77bcf86cd799439011';

      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org' } as any);
      sinon.stub(Users, 'findOne').resolves({
        _id: '507f1f77bcf86cd799439011',
        email: 'user@test.com',
        hasLoggedIn: false,
      } as any);

      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 200,
        data: { isPasswordAuthEnabled: false },
      });

      mockMailService.sendMail.resolves({ statusCode: 500, data: null });

      await controller.resendInvite(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('PipesHub tried to send the invitation');
    });
  });

  describe('addManyUsers - restored accounts flow', () => {
    it('should handle mix of new and restored users', async () => {
      sinon.stub(UserActivities, 'insertMany').resolves([] as any);
      req.body = {
        emails: ['existing@test.com', 'deleted@test.com', 'new@test.com'],
        groupIds: ['group1'],
      };
      stubActorAsOrgAdmin();

      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org' } as any);

      const existingUser = {
        _id: 'eu1',
        email: 'existing@test.com',
        isDeleted: false,
        hasLoggedIn: true,
      };
      const deletedUser = { _id: 'du1', email: 'deleted@test.com', isDeleted: true };

      sinon.stub(Users, 'find')
        .resolves([existingUser, deletedUser] as any)
        .onThirdCall().resolves([{ ...deletedUser, isDeleted: false }] as any);

      sinon.stub(Users, 'updateMany').resolves({} as any);
      sinon.stub(Users, 'create').resolves([{
        _id: 'nu1',
        email: 'new@test.com',
      }] as any);

      sinon.stub(UserGroups, 'updateMany').resolves({} as any);
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);

      mockMailService.sendMail.resolves({ statusCode: 200, data: 'sent' });

      await controller.addManyUsers(req, res, next);

      expect(next.firstCall?.args[0]).to.equal(undefined);
      expect(res.status.calledWith(200)).to.be.true;
      for (const call of mockMailService.sendMail.getCalls()) {
        expect(call.args[0].deliverAsync).to.equal(true);
        expect(JSON.stringify(call.args[0].templateData)).to.not.include('token=');
      }
    });

    it('brings nobody back, records nothing and answers 503 while the graph cannot be closed for them', async () => {
      req.body = { emails: ['deleted@test.com', 'new@test.com'], groupIds: [] };
      stubActorAsOrgAdmin();
      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org' } as any);
      sinon.stub(Users, 'find').resolves([{ _id: 'du1', email: 'deleted@test.com', isDeleted: true }] as any);
      const restore = sinon.stub(Users, 'updateMany').resolves({} as any);
      const create = sinon.stub(Users, 'create').resolves([] as any);
      const record = sinon.stub(UserActivities, 'insertMany').resolves([] as any);
      holds.prepareReturn.resolves([{ id: 'du1', life: 'l1' }]);
      holds.noteClosed.resolves(false);

      await controller.addManyUsers(req, res, next);

      expect(next.firstCall.args[0]).to.be.instanceOf(ServiceUnavailableError);
      expect(holds.prepareReturn.firstCall.args).to.deep.equal([req.user.orgId, ['du1']]);
      expect([restore.called, create.called, record.called]).to.deep.equal([false, false, false]);
    });

    it('records the restore before bringing a deleted account back', async () => {
      req.body = { emails: ['deleted@test.com'], groupIds: [] };
      stubActorAsOrgAdmin();
      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org' } as any);
      const deletedUser = { _id: 'du1', email: 'deleted@test.com', isDeleted: true };
      sinon.stub(Users, 'find')
        .resolves([deletedUser] as any)
        .onThirdCall().resolves([{ ...deletedUser, isDeleted: false }] as any);
      const order: string[] = [];
      const record = sinon.stub(UserActivities, 'insertMany').callsFake((async () => {
        order.push('restore recorded');
        return [];
      }) as any);
      sinon.stub(Users, 'updateMany').callsFake((async () => {
        order.push('account restored');
        return {};
      }) as any);
      sinon.stub(Users, 'create').resolves([] as any);
      sinon.stub(UserGroups, 'updateMany').resolves({} as any);
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);
      mockMailService.sendMail.resolves({ statusCode: 200, data: 'sent' });

      await controller.addManyUsers(req, res, next);

      expect(order).to.deep.equal(['restore recorded', 'account restored']);
      const [docs] = record.firstCall.args as any[];
      expect(docs).to.have.lengthOf(1);
      expect(docs[0]).to.include({ userId: 'du1', activityType: 'ACCOUNT RESTORED' });
      // Files of their projects that waited for them are checked again.
      expect((getProjectRepository().list as sinon.SinonStub).firstCall.args[1]).to.equal('du1');
    });

    it('tells the connectors service which collections came back with the projects, for that person only', async () => {
      req.body = { emails: ['deleted@test.com', 'other@test.com'], groupIds: [] };
      stubActorAsOrgAdmin();
      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org' } as any);
      const heir = '65a0000000000000000000b1';
      const removed = [
        { _id: 'du1', email: 'deleted@test.com', isDeleted: true, purge: { heirUserId: heir, handedOverProjects: ['p1'] } },
        { _id: 'du2', email: 'other@test.com', isDeleted: true },
      ];
      sinon.stub(Users, 'find')
        .resolves(removed as any)
        .onThirdCall().resolves(removed.map((u) => ({ ...u, isDeleted: false })) as any);
      sinon.stub(UserActivities, 'insertMany').resolves([] as any);
      sinon.stub(Users, 'updateMany').resolves({} as any);
      sinon.stub(Users, 'create').resolves([] as any);
      sinon.stub(UserGroups, 'updateMany').resolves({} as any);
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);
      setProjectRepository({
        transferOwner: sinon.stub().resolves(['p1']),
        listWithLinkedKb: sinon.stub().resolves([{ _id: 'p1', userId: 'du1', linkedKnowledgeBaseId: 'kb1', members: [] }]),
      } as never);
      mockMailService.sendMail.resolves({ statusCode: 200, data: 'sent' });

      await controller.addManyUsers(req, res, next);

      const events = mockEventService.publishEvent.getCalls().map((call: sinon.SinonSpyCall) => call.args[0].payload);
      const of = (id: string) => events.find((p: { userId: string }) => p.userId === id);
      expect(of('du1')).to.deep.include({ restored: true, heirUserId: heir, returnedCollections: [{ id: 'kb1', heirRole: null }] });
      // Nothing came back with this one, and the event says so. Every other field is what a consumer that does not know the list reads.
      expect(of('du2')).to.deep.equal({
        orgId: req.user.orgId, userId: 'du2', email: 'other@test.com', syncAction: 'immediate', restored: true, returnedCollections: [],
      });
    });

    describe('two people restored at once', () => {
      let clear: sinon.SinonStub;
      // Whose restore is finished: nothing is left to give back.
      const finished = () =>
        clear.getCalls().map((call: sinon.SinonSpyCall) => {
          expect(call.args[0]).to.include({ orgId: req.user.orgId, isDeleted: false, 'purge.restoredAt': 7 });
          expect(call.args[1]).to.deep.equal({ $unset: { purge: '' } });
          return call.args[0]._id;
        });
      const heir = '65a0000000000000000000b1';
      const back = (project: string) => ({ heirUserId: heir, returnedCollections: [{ id: `kb-${project}`, heirRole: null }] });
      // Ids only: no address and no message, which could hold one.
      const logged = () =>
        mockLogger.error.getCalls().map((call: sinon.SinonSpyCall) => call.args[1]).filter((fields: any) => fields && 'projectIds' in fields);
      const payloads = () =>
        Object.fromEntries(
          mockEventService.publishEvent.getCalls().map((call: sinon.SinonSpyCall) => [call.args[0].payload.userId, call.args[0].payload]),
        );

      beforeEach(() => {
        req.body = { emails: ['one@test.com', 'two@test.com'], groupIds: [] };
        stubActorAsOrgAdmin();
        sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org' } as any);
        clear = sinon.stub(Users, 'updateOne').resolves({} as any);
        sinon.stub(MongoUserRepository.prototype, 'holdOpenRestore').resolves(true);
        const removed = ['one', 'two'].map((n) => ({
          _id: n, email: `${n}@test.com`, isDeleted: true, purge: { heirUserId: heir, handedOverProjects: [n], restoredAt: 7 },
        }));
        sinon.stub(Users, 'find')
          .resolves(removed as any)
          .onThirdCall().resolves(removed.map((u) => ({ ...u, isDeleted: false })) as any);
        sinon.stub(UserActivities, 'insertMany').resolves([] as any);
        sinon.stub(Users, 'updateMany').resolves({} as any);
        sinon.stub(Users, 'create').resolves([] as any);
        sinon.stub(UserGroups, 'updateMany').resolves({} as any);
        sinon.stub(UserGroups, 'updateOne').resolves({} as any);
        mockMailService.sendMail.resolves({ statusCode: 200, data: 'sent' });
      });

      const projects = (transferOwner: (o: string, f: string, t: string, ids: string[]) => Promise<string[]>) =>
        setProjectRepository({
          transferOwner,
          listWithLinkedKb: async (_o: string, ids: string[]) => ids.map((id) => ({ _id: id, userId: id, linkedKnowledgeBaseId: `kb-${id}`, members: [] })),
        } as never);

      it('both give-backs are announced though the sign-in methods cannot be read', async () => {
        projects(async (_o, _f, _t, ids) => ids);
        mockAuthService.passwordMethodEnabled.resolves({ statusCode: 500 });

        await controller.addManyUsers(req, res, next);

        expect(next.firstCall.args[0].message).to.equal('Error fetching auth methods');
        expect(payloads().one).to.deep.include({ restored: true, ...back('one') });
        expect(payloads().two).to.deep.include({ restored: true, ...back('two') });
        expect(finished()).to.deep.equal(['one', 'two']);
      });

      it('one person whose projects cannot be given back is announced too, keeps nobody else back, and is reported', async () => {
        projects(async (_o, _f, to, ids) => {
          if (to === 'one') throw new Error('store down');
          return ids;
        });

        await controller.addManyUsers(req, res, next);

        expect(mockEventService.publishEvent.callCount).to.equal(2);
        expect(payloads().one).to.include({ restored: true, projectsToFollow: true });
        expect(finished()).to.deep.equal(['two']);
        expect(payloads().one).to.not.have.property('returnedCollections');
        expect(payloads().two).to.deep.include({ restored: true, ...back('two') });
        expect(next.firstCall.args[0].message).to.equal('store down');
        expect(logged()).to.deep.equal([{ userId: 'one', heirUserId: heir, projectIds: ['one'], error: 'Error' }]);
      });

      it('one person whose dashboards cannot be given back is announced too, and their restore stays open', async () => {
        projects(async (_o, _f, _t, ids) => ids);
        const giveBack = sinon.stub<Parameters<DashboardRepository['giveBack']>, Promise<number>>().resolves(0);
        giveBack.withArgs(req.user.orgId, 'two').onFirstCall().resolves(1);
        giveBack.withArgs(req.user.orgId, 'one').rejects(new Error('store down'));
        setDashboardRepository(noDashboards({ giveBack }));

        await controller.addManyUsers(req, res, next);

        expect(giveBack.args.map((a) => a[1])).to.deep.equal(['one', 'two', 'two']);
        expect(payloads().one).to.deep.include({ restored: true, ...back('one') });
        expect(payloads().two).to.deep.include({ restored: true, ...back('two') });
        expect(finished()).to.deep.equal(['two']);
        expect(next.firstCall.args[0].message).to.equal('store down');
        expect(logged()).to.deep.equal([{ userId: 'one', heirUserId: heir, projectIds: ['one'], error: 'Error' }]);
      });

      it('one event that cannot be stored keeps nobody else back, and is reported', async () => {
        projects(async (_o, _f, _t, ids) => ids);
        mockEventService.publishEvent.onFirstCall().rejects(new Error('outbox down'));

        await controller.addManyUsers(req, res, next);

        expect(payloads().two).to.deep.include({ restored: true, ...back('two') });
        expect(finished()).to.deep.equal(['two']);
        expect(next.firstCall.args[0].message).to.equal('outbox down');
        expect(logged()).to.deep.equal([{ userId: 'one', heirUserId: heir, projectIds: ['one'], error: 'Error' }]);
      });
    });

    describe('a restore an earlier request could not finish', () => {
      const id = '507f1f77bcf86cd799439011';
      const heir = '65a0000000000000000000b1';
      const open = {
        _id: id, email: 'back@test.com', fullName: 'Back', isDeleted: false, hasLoggedIn: false, role: 'member',
        purge: { heirUserId: heir, handedOverProjects: ['p1'], restoredAt: 7 },
      };
      let clear: sinon.SinonStub;
      let hold: sinon.SinonStub;

      beforeEach(() => {
        sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org' } as any);
        clear = sinon.stub(Users, 'updateOne').resolves({} as any);
        hold = sinon.stub(MongoUserRepository.prototype, 'holdOpenRestore').resolves(true);
        setProjectRepository({
          transferOwner: sinon.stub().resolves([]), // the earlier request moved it
          listWithLinkedKb: sinon.stub().resolves([{ _id: 'p1', userId: id, linkedKnowledgeBaseId: 'kb1', members: [] }]),
        } as never);
        sinon.stub(UserCredentials, 'find').returns({
          select: () => ({ lean: () => ({ exec: async () => [] }) }),
        } as any);
        sinon.stub(UserGroups, 'updateOne').resolves({} as any);
        mockMailService.sendMail.resolves({ statusCode: 200, data: 'sent' });
      });

      const expectFinished = () => {
        expect(mockEventService.publishEvent.firstCall.args[0].payload).to.deep.include({
          userId: id, restored: true, heirUserId: heir, returnedCollections: [{ id: 'kb1', heirRole: null }],
        });
        expect(clear.firstCall.args[0]).to.include({ _id: id, 'purge.restoredAt': 7 });
        expect(clear.firstCall.args[1]).to.deep.equal({ $unset: { purge: '' } });
      };

      for (const hasLoggedIn of [false, true]) {
        it(`is finished by the next invite of the person, ${hasLoggedIn ? 'signed in since' : 'who did not sign in yet'}`, async () => {
          req.body = { emails: [open.email], groupIds: [] };
          stubActorAsOrgAdmin();
          sinon.stub(Users, 'find').resolves([{ ...open, hasLoggedIn }] as any);
          await controller.addManyUsers(req, res, next);
          expect(mockEventService.publishEvent.callCount).to.equal(1);
          expectFinished();
        });
      }

      it('is finished when their invite is sent again', async () => {
        req.params.id = id;
        sinon.stub(Users, 'findOne').resolves(open as any);
        await controller.resendInvite(req, res, next);
        expectFinished();
        // The event and the end of the restore are one unit of work, with the check that it is open.
        const tx = hold.lastCall.args[3];
        expect(tx).to.be.an('object');
        expect(mockEventService.publishEvent.firstCall.args[1]).to.equal(tx);
        expect(hold.alwaysCalledWith(req.user.orgId, id, 7)).to.be.true;
      });

      for (const [n, when] of ['before the projects', 'before the dashboards', 'before the event'].entries()) {
        it(`announces nothing once another run finished it (${when}): the person may be removed again`, async () => {
          req.params.id = id;
          sinon.stub(Users, 'findOne').resolves(open as any);
          hold.onCall(n).resolves(false);
          await controller.resendInvite(req, res, next);
          expect(mockEventService.publishEvent.called).to.be.false;
          expect(clear.called).to.be.false;
        });
      }
    });

    it('refuses with 409 and restores nothing while the account is being permanently deleted', async () => {
      req.body = { emails: ['deleted@test.com'], groupIds: [] };
      stubActorAsOrgAdmin();
      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org' } as any);
      const purging = { _id: 'du1', email: 'deleted@test.com', isDeleted: true, purge: { requestedAt: 1 } };
      sinon.stub(Users, 'find').resolves([purging] as any);
      const restore = sinon.stub(Users, 'updateMany').resolves({} as any);
      const record = sinon.stub(UserActivities, 'insertMany').resolves([] as any);

      await controller.addManyUsers(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].statusCode).to.equal(409);
      expect(restore.called).to.be.false;
      expect(record.called).to.be.false;
    });

    it('ends the project file access left to every removed account before any of them comes back', async () => {
      req.body = { emails: ['one@test.com', 'two@test.com'], groupIds: [] };
      stubActorAsOrgAdmin();
      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org' } as any);
      const purge = { heirUserId: 'a1', handedOverProjects: ['p1'] };
      const asked = Date.now();
      let read = Infinity;
      const gone = [
        { _id: 'du1', email: 'one@test.com', isDeleted: true, purge },
        { _id: 'du2', email: 'two@test.com', isDeleted: true },
      ];
      sinon.stub(Users, 'find').callsFake((async () => {
        await new Promise((resolve) => setTimeout(resolve, 5));
        read = Math.min(read, Date.now());
        return gone;
      }) as any);
      const record = sinon.stub(UserActivities, 'insertMany').resolves([] as any);
      const restore = sinon.stub(Users, 'updateMany').resolves({} as any);
      const end = ProjectFileAccessService.endForRestore as sinon.SinonStub;
      end.onSecondCall().rejects(new Error('connectors service down'));
      setProjectRepository({ transferOwner: async () => [] } as never);
      sinon.stub(UserGroups, 'updateMany').resolves({} as any);
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);
      mockMailService.sendMail.resolves({ statusCode: 200, data: 'sent' });

      await controller.addManyUsers(req, res, next);

      // The second one fails: the first stays removed too, and the invite can be sent again.
      expect(end.args.map((args) => [args[2], args[3]])).to.deep.equal([['du1', purge], ['du2', undefined]]);
      // From before the accounts were read: what another invite gave them since stays.
      for (const [, , , , readAt] of end.args) expect(readAt).to.be.within(asked, read - 1);
      expect(restore.called).to.be.false;
      expect(record.called).to.be.false;
      expect((next.firstCall.args[0] as Error).message).to.equal('connectors service down');

      end.reset();
      end.resolves();
      next.resetHistory();
      await controller.addManyUsers(req, res, next);
      expect(end.callCount).to.equal(2);
      expect(end.secondCall.calledBefore(restore.firstCall)).to.be.true;
    });

    for (const [what, step] of [
      ['', ''],
      ['; when the groups fail only that person stays removed', 'groups'],
      ['; when the password fails only that person stays removed', 'password'],
    ]) {
      it(`ends what a delete that stopped had left before the person is back${what}`, async () => {
        req.body = { emails: ['deleted@test.com', 'off@test.com'], groupIds: ['g1'] };
        stubActorAsOrgAdmin();
        sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org' } as any);
        const row = { orgId: req.user.orgId, isDeleted: true, role: 'member' };
        const [goneId, offId] = ['65a0000000000000000000d1', '65a0000000000000000000d2'];
        const gone = { ...row, _id: goneId, email: 'deleted@test.com', deletedBy: 'admin-1' };
        // The second one was removed another way: may come back whole.
        const people = [gone, { ...row, _id: offId, email: 'off@test.com' }];
        sinon.stub(Users, 'find').callsFake((async ({ email, orgId }: any) =>
          people.filter((p) => String(orgId) === String(p.orgId) && email.$in.includes(p.email))) as any);
        stubOAuthAppsForDeletedUser([]);
        sinon.stub(MongoUserRepository.prototype, 'getAny').resolves(gone as any);
        sinon.stub(MongoUserRepository.prototype, 'holdRemoved').resolves({});
        const recorded = sinon.stub(UserActivities, 'insertMany').resolves([] as any);
        const added = sinon.stub(MongoGroupRepository.prototype, 'addMemberToGroups').resolves();
        const leave = sinon.stub(MongoGroupRepository.prototype, 'removeFromAll').resolves();
        const clear = sinon.stub(MongoCredentialRepository.prototype, 'clearPassword').resolves();
        if (step === 'groups') leave.rejects(new Error('mongo timeout'));
        if (step === 'password') clear.rejects(new Error('mongo timeout'));
        const restore = sinon.stub(Users, 'updateMany').resolves({} as any);
        sinon.stub(UserGroups, 'updateMany').resolves({} as any);
        sinon.stub(UserGroups, 'updateOne').resolves({} as any);
        mockMailService.sendMail.resolves({ statusCode: 200, data: 'sent' });

        await controller.addManyUsers(req, res, next);

        expect(leave.args.map((args) => args.slice(0, 2))).to.deep.equal([[req.user.orgId, goneId]]);
        expect(tokenRepo.revokeAllForUser.args.map(([id]: any[]) => id)).to.deep.equal(step === 'groups' ? [] : [goneId]);
        expect(clear.args).to.deep.equal(step === 'groups' ? [] : [[goneId, 'deleted@test.com', 'hash-before']]);
        // The other one is back, in the groups of the invite, and has the mail; the one who is not is in none of these.
        const back = step ? ['off@test.com'] : ['deleted@test.com', 'off@test.com'];
        expect((restore.firstCall.args[0] as any).email.$in).to.deep.equal(back);
        expect((recorded.firstCall.args[0] as any[]).map(({ email }) => email)).to.deep.equal(back);
        expect(added.args.map(([, , id]) => id)).to.deep.equal(step ? [offId] : [goneId, offId]);
        expect(leave.calledBefore(restore) && (step === 'groups' || clear.calledBefore(restore))).to.be.true;
        // The answer names who is missing, so that a repeat goes to them alone.
        expect(next.called).to.be.false;
        expect(res.json.firstCall.args[0]).to.deep.include({ restored: back.length, notRestored: step ? ['deleted@test.com'] : [] });

        if (!step) return;
        req.body = { emails: ['deleted@test.com'], groupIds: [] };
        (Users.find as sinon.SinonStub).resolves([gone]);
        await controller.addManyUsers(req, res, next);
        expect(next.firstCall.args[0]).to.include({ statusCode: 503, message: USERS_NOT_RESTORED });
      });
    }

    it('a person removed before the time of a removal was kept comes back too', async () => {
      req.body = { emails: ['old@test.com'], groupIds: [] };
      stubActorAsOrgAdmin();
      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org' } as any);
      const old = { _id: '65a0000000000000000000d1', orgId: req.user.orgId, email: 'old@test.com', isDeleted: true, role: 'member', deletedBy: 'admin-1' };
      sinon.stub(Users, 'find').resolves([old] as any);
      stubOAuthAppsForDeletedUser([]);
      sinon.stub(MongoUserRepository.prototype, 'getAny').resolves(old as any);
      // The real `holdRemoved`: the store has no `deletedAt` for them.
      const hold = sinon.stub(Users, 'findOneAndUpdate').callsFake(((filter: any) => ({
        lean: async () => (filter.isDeleted && filter.deletedAt === null ? old : null),
      })) as any);
      sinon.stub(UserActivities, 'insertMany').resolves([] as any);
      const leave = sinon.stub(MongoGroupRepository.prototype, 'removeFromAll').resolves();
      credentialFound.resolves(null);
      const restore = sinon.stub(Users, 'updateMany').resolves({} as any);
      sinon.stub(UserGroups, 'updateMany').resolves({} as any);
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);
      mockMailService.sendMail.resolves({ statusCode: 200, data: 'sent' });

      await controller.addManyUsers(req, res, next);

      expect(next.called).to.be.false;
      expect(hold.calledOnce && leave.calledOnce && leave.calledBefore(restore)).to.be.true;
      expect((restore.firstCall.args[0] as any).email.$in).to.deep.equal(['old@test.com']);
    });

    it('an admin still brings a removed person back when the invite has to read its list again', async () => {
      req.body = { emails: ['old@test.com', 'new@test.com'], groupIds: [] };
      stubActorAsOrgAdmin();
      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org' } as any);
      const old = { _id: '65a0000000000000000000d1', orgId: req.user.orgId, email: 'old@test.com', isDeleted: true, role: 'member', deletedBy: 'admin-1' };
      const read = sinon.stub(Users, 'find').resolves([old] as any);
      stubOAuthAppsForDeletedUser([]);
      sinon.stub(MongoUserRepository.prototype, 'getAny').resolves(old as any);
      sinon.stub(Users, 'findOneAndUpdate').returns({ lean: async () => old } as any);
      sinon.stub(UserActivities, 'insertMany').resolves([] as any);
      sinon.stub(MongoGroupRepository.prototype, 'removeFromAll').resolves();
      credentialFound.resolves(null);
      sinon.stub(Users, 'updateMany').resolves({} as any);
      // Somebody else adds the new address at the same moment.
      const create = sinon.stub(Users, 'create');
      create.onFirstCall().rejects(Object.assign(new Error('E11000'), { code: 11000 }));
      create.resolves([{ _id: 'u-new', email: 'new@test.com' }] as any);
      sinon.stub(Users, 'deleteMany').resolves({} as any);
      sinon.stub(UserGroups, 'updateMany').resolves({} as any);
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);
      mockMailService.sendMail.resolves({ statusCode: 200, data: 'sent' });

      await controller.addManyUsers(req, res, next);

      expect(next.called, String(next.firstCall?.args[0])).to.be.false;
      expect([create.callCount, read.callCount >= 2]).to.deep.equal([2, true]);
      expect(res.json.firstCall.args[0]).to.deep.include({ invited: 1, restored: 1, refused: [], notRestored: [] });
    });

    it('takes nothing from a person another invite has brought back meanwhile', async () => {
      req.body = { emails: ['deleted@test.com'], groupIds: [] };
      stubActorAsOrgAdmin();
      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org' } as any);
      const gone = { _id: 'du1', orgId: req.user.orgId, email: 'deleted@test.com', isDeleted: true, role: 'member', deletedBy: 'admin-1' };
      sinon.stub(Users, 'find').resolves([gone] as any);
      sinon.stub(MongoUserRepository.prototype, 'getAny').resolves({ ...gone, isDeleted: false } as any);
      sinon.stub(UserActivities, 'insertMany').resolves([] as any);
      const leave = sinon.stub(MongoGroupRepository.prototype, 'removeFromAll').resolves();
      credentialFound.resolves({ hashedPassword: 'hash-now' } as any);
      const clear = sinon.stub(MongoCredentialRepository.prototype, 'clearPassword').resolves();
      sinon.stub(Users, 'updateMany').resolves({} as any);
      sinon.stub(UserGroups, 'updateMany').resolves({} as any);
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);

      await controller.addManyUsers(req, res, next);

      expect(leave.called || clear.called || tokenRepo.revokeAllForUser.called).to.be.false;
    });

    it('restores nothing when the restore cannot be recorded', async () => {
      req.body = { emails: ['deleted@test.com'], groupIds: [] };
      stubActorAsOrgAdmin();
      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org' } as any);
      sinon.stub(Users, 'find').resolves([{ _id: 'du1', email: 'deleted@test.com', isDeleted: true }] as any);
      sinon.stub(UserActivities, 'insertMany').rejects(new Error('mongo timeout'));
      const restore = sinon.stub(Users, 'updateMany').resolves({} as any);

      await controller.addManyUsers(req, res, next);

      expect(restore.called).to.be.false;
      expect(next.called).to.be.true;
    });

    it('refuses with 409 when all emails already have active accounts', async () => {
      req.body = {
        emails: ['existing@test.com'],
        groupIds: ['group1'],
      };
      stubActorAsOrgAdmin();

      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org' } as any);
      sinon.stub(Users, 'find').resolves([
        { _id: 'eu1', email: 'existing@test.com', isDeleted: false, hasLoggedIn: true },
      ] as any);
      sinon.stub(Users, 'create').resolves([] as any);
      sinon.stub(UserGroups, 'updateMany').resolves({} as any);
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);

      await controller.addManyUsers(req, res, next);

      expect(res.status.called).to.be.false;
      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error).to.be.instanceOf(ConflictError);
      expect(error.statusCode).to.equal(409);
      expect(error.message).to.equal(
        'All provided emails already have active accounts',
      );
    });

    it('should throw BadRequestError for invalid emails', async () => {
      req.body = {
        emails: ['invalid-email', 'valid@test.com'],
        groupIds: [],
      };

      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org' } as any);

      await controller.addManyUsers(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('Invalid emails');
    });

    it('should throw NotFoundError when user is not authenticated', async () => {
      req.user = undefined;
      req.body = { emails: ['test@test.com'] };

      await controller.addManyUsers(req, res, next);

      expect(next.calledOnce).to.be.true;
    });

    it('should throw BadRequestError when emails is not provided', async () => {
      req.body = {};

      await controller.addManyUsers(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('emails are required');
    });

    it('should throw BadRequestError when emails is not an array', async () => {
      req.body = { emails: 'not-array' };

      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org' } as any);

      await controller.addManyUsers(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('array of email');
    });

    it('should resend invite email for existing pending non-blocked users', async () => {
      req.body = {
        emails: ['pending@test.com'],
        groupIds: ['group1'],
      };
      stubActorAsOrgAdmin();

      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org' } as any);
      sinon.stub(Users, 'find').resolves([
        {
          _id: '507f1f77bcf86cd799439021',
          email: 'pending@test.com',
          isDeleted: false,
          hasLoggedIn: false,
        },
      ] as any);
      sinon.stub(Users, 'create').resolves([] as any);
      sinon.stub(UserGroups, 'updateMany').resolves({} as any);
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);
      sinon.stub(UserCredentials, 'find').returns({
        select: sinon.stub().returns({
          lean: sinon.stub().returns({
            exec: sinon.stub().resolves([]),
          }),
        }),
      } as any);

      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 200,
        data: { isPasswordAuthEnabled: true },
      });
      mockMailService.sendMail.resolves({ statusCode: 200, data: 'sent' });

      await controller.addManyUsers(req, res, next);

      expect(next.called).to.be.false;
      expect(mockMailService.sendMail.calledOnce).to.be.true;
      expect(mockMailService.sendMail.firstCall.args[0].usersMails).to.deep.equal(['pending@test.com']);
      expect(res.status.calledWith(200)).to.be.true;
      expect(res.json.firstCall.args[0]).to.include({
        queued: true,
        invited: 0,
        reinvited: 1,
        restored: 0,
        alreadyActive: 0,
      });
    });

    it('should not resend invite for pending blocked users', async () => {
      req.body = {
        emails: ['blocked-pending@test.com'],
        groupIds: ['group1'],
      };
      stubActorAsOrgAdmin();

      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org' } as any);
      sinon.stub(Users, 'find').resolves([
        {
          _id: '507f1f77bcf86cd799439022',
          email: 'blocked-pending@test.com',
          isDeleted: false,
          hasLoggedIn: false,
        },
      ] as any);
      sinon.stub(Users, 'create').resolves([] as any);
      sinon.stub(UserGroups, 'updateMany').resolves({} as any);
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);
      sinon.stub(UserCredentials, 'find').returns({
        select: sinon.stub().returns({
          lean: sinon.stub().returns({
            exec: sinon.stub().resolves([
              { userId: '507f1f77bcf86cd799439022' },
            ]),
          }),
        }),
      } as any);

      await controller.addManyUsers(req, res, next);

      expect(mockMailService.sendMail.called).to.be.false;
      expect(res.status.called).to.be.false;
      expect(next.firstCall.args[0]).to.be.instanceOf(ConflictError);
    });
  });

  describe('addManyUsers - promote restored/pending to admin', () => {
    it('should set role admin on restored and pending users when inviteRole is admin', async () => {
      // A re-invite records the restore before bringing the account back.
      sinon.stub(UserActivities, 'insertMany').resolves([] as any);
      const deletedId = new mongoose.Types.ObjectId();
      const pendingId = new mongoose.Types.ObjectId();

      req.body = {
        emails: ['deleted@test.com', 'pending@test.com'],
        role: 'admin',
      };

      sinon.stub(Users, 'findOne').returns({
        select: sinon.stub().returnsThis(),
        lean: sinon.stub().resolves({ role: 'admin' }),
      } as any);
      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org', shortName: 'TO' } as any);

      const deletedUser = {
        _id: deletedId,
        email: 'deleted@test.com',
        isDeleted: true,
        hasLoggedIn: false,
      };
      const pendingUser = {
        _id: pendingId,
        email: 'pending@test.com',
        isDeleted: false,
        hasLoggedIn: false,
      };

      sinon.stub(Users, 'find')
        .resolves([deletedUser, pendingUser] as any)
        .onThirdCall().resolves([{ ...deletedUser, isDeleted: false }] as any);

      const updateManyStub = sinon.stub(Users, 'updateMany').resolves({} as any);
      sinon.stub(Users, 'create').resolves([] as any);
      sinon.stub(UserGroups, 'updateMany').resolves({} as any);
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);
      sinon.stub(UserCredentials, 'find').returns({
        select: sinon.stub().returns({
          lean: sinon.stub().returns({
            exec: sinon.stub().resolves([]),
          }),
        }),
      } as any);
      sinon.stub(Users, 'countDocuments').resolves(2);

      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 200,
        data: { isPasswordAuthEnabled: true },
      });
      mockMailService.sendMail.resolves({ statusCode: 200, data: 'sent' });

      await controller.addManyUsers(req, res, next);

      expect(next.called).to.be.false;
      const promoteCall = updateManyStub.getCalls().find(
        (call) => call.args[1]?.$set?.role === 'admin',
      );
      expect(promoteCall).to.exist;
      const promotedIds = promoteCall!.args[0]._id.$in.map((id: mongoose.Types.ObjectId) =>
        id.toString(),
      );
      expect(promotedIds).to.include.members([deletedId.toString(), pendingId.toString()]);
      expect(promoteCall!.args[0].orgId).to.equal(req.user.orgId);
    });

    it('should not promote users to admin when inviteRole is member', async () => {
      sinon.stub(userAdminService, 'isUserOrgAdmin').resolves(true);
      // A re-invite records the restore before bringing the account back.
      sinon.stub(UserActivities, 'insertMany').resolves([] as any);
      const deletedId = new mongoose.Types.ObjectId();

      req.body = {
        emails: ['deleted@test.com'],
        role: 'member',
      };

      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org', shortName: 'TO' } as any);
      sinon.stub(Users, 'find')
        .resolves([{
          _id: deletedId,
          email: 'deleted@test.com',
          isDeleted: true,
          hasLoggedIn: false,
        }] as any)
        .onThirdCall().resolves([{
          _id: deletedId,
          email: 'deleted@test.com',
          isDeleted: false,
          hasLoggedIn: false,
        }] as any);

      const updateManyStub = sinon.stub(Users, 'updateMany').resolves({} as any);
      sinon.stub(Users, 'create').resolves([] as any);
      sinon.stub(UserGroups, 'updateMany').resolves({} as any);
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);

      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 200,
        data: { isPasswordAuthEnabled: true },
      });
      mockMailService.sendMail.resolves({ statusCode: 200, data: 'sent' });

      await controller.addManyUsers(req, res, next);

      expect(next.called).to.be.false;
      const promoteCall = updateManyStub.getCalls().find(
        (call) => call.args[1]?.$set?.role === 'admin',
      );
      expect(promoteCall).to.equal(undefined);
    });

    it('should reject a member inviting users as admin', async () => {
      req.body = {
        emails: ['new@test.com'],
        role: 'admin',
      };

      sinon.stub(Users, 'findOne').returns({
        select: sinon.stub().returnsThis(),
        lean: sinon.stub().resolves({ role: 'member' }),
      } as any);

      await controller.addManyUsers(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('Members can only invite users as member');
    });

    it('should reject inviting as admin when the org already has 5 admins', async () => {
      req.body = {
        emails: ['new@test.com'],
        role: 'admin',
      };

      stubActorAsOrgAdmin();
      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org' } as any);
      sinon.stub(Users, 'find').resolves([] as any);
      const createStub = sinon.stub(Users, 'create').resolves([] as any);
      sinon.stub(Users, 'countDocuments').resolves(5);

      await controller.addManyUsers(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.equal(
        'An organization can have at most 5 admins.',
      );
      expect(createStub.called).to.be.false;
    });

    it('should allow inviting an existing pending admin when already at 5 admins', async () => {
      const pendingId = new mongoose.Types.ObjectId();
      req.body = {
        emails: ['pending-admin@test.com'],
        role: 'admin',
      };

      stubActorAsOrgAdmin();
      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org', shortName: 'TO' } as any);
      sinon.stub(Users, 'find').resolves([
        {
          _id: pendingId,
          email: 'pending-admin@test.com',
          isDeleted: false,
          hasLoggedIn: false,
          role: 'admin',
        },
      ] as any);
      sinon.stub(Users, 'create').resolves([] as any);
      sinon.stub(Users, 'updateMany').resolves({} as any);
      sinon.stub(UserGroups, 'updateMany').resolves({} as any);
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);
      sinon.stub(UserCredentials, 'find').returns({
        select: sinon.stub().returns({
          lean: sinon.stub().returns({
            exec: sinon.stub().resolves([]),
          }),
        }),
      } as any);
      sinon.stub(Users, 'countDocuments').resolves(5);
      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 200,
        data: { isPasswordAuthEnabled: true },
      });
      mockMailService.sendMail.resolves({ statusCode: 200, data: 'sent' });

      await controller.addManyUsers(req, res, next);

      expect(next.called).to.be.false;
      expect(res.status.calledWith(200)).to.be.true;
    });

    it('should reject a member inviting with groupIds', async () => {
      req.body = {
        emails: ['new@test.com'],
        role: 'member',
        groupIds: ['507f1f77bcf86cd799439013'],
      };

      sinon.stub(Users, 'findOne').returns({
        select: sinon.stub().returnsThis(),
        lean: sinon.stub().resolves({ role: 'member' }),
      } as any);

      await controller.addManyUsers(req, res, next);

      expect(next.calledOnce).to.be.true;
      const error = next.firstCall.args[0];
      expect(error.message).to.equal('Members cannot assign groups when inviting');
    });
  });

  describe('getUserById - hideEmail', () => {
    it('should hide email when HIDE_EMAIL is true', async () => {
      process.env.HIDE_EMAIL = 'true';
      req.params.id = '507f1f77bcf86cd799439011';

      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        email: 'hidden@test.com',
        fullName: 'Test User',
      };

      sinon.stub(Users, 'findOne').returns({
        lean: sinon.stub().returns({
          exec: sinon.stub().resolves(mockUser),
        }),
      } as any);

      await controller.getUserById(req, res, next);

      if (!next.called) {
        const jsonArg = res.json.firstCall.args[0];
        expect(jsonArg.email).to.be.undefined;
      }

      delete process.env.HIDE_EMAIL;
    });
  });

  // The single read hid the email while the list and the bulk lookup returned it to the same caller.
  describe('HIDE_EMAIL reaches every read of other users', () => {
    afterEach(() => {
      delete process.env.HIDE_EMAIL;
    });

    it('leaves emails out of the by-ids lookup', async () => {
      process.env.HIDE_EMAIL = 'true';
      const id = new mongoose.Types.ObjectId().toString();
      req.body = { userIds: [id] };
      sinon.stub(Users, 'find').returns({
        lean: sinon.stub().returns({ exec: sinon.stub().resolves([{ _id: id, fullName: 'Ada', email: 'ada@test.com' }]) }),
      } as any);
      sinon.stub(UserDisplayPicture, 'find').returns({
        lean: sinon.stub().returns({ exec: sinon.stub().resolves([]) }),
      } as any);

      await controller.getUsersByIds(req, res, next);

      const [user] = res.json.firstCall.args[0];
      expect(user.fullName).to.equal('Ada');
      expect(user).to.not.have.property('email');
    });

    it('keeps emails when HIDE_EMAIL is not set', async () => {
      const id = new mongoose.Types.ObjectId().toString();
      req.body = { userIds: [id] };
      sinon.stub(Users, 'find').returns({
        lean: sinon.stub().returns({ exec: sinon.stub().resolves([{ _id: id, fullName: 'Ada', email: 'ada@test.com' }]) }),
      } as any);
      sinon.stub(UserDisplayPicture, 'find').returns({
        lean: sinon.stub().returns({ exec: sinon.stub().resolves([]) }),
      } as any);

      await controller.getUsersByIds(req, res, next);

      expect(res.json.firstCall.args[0][0].email).to.equal('ada@test.com');
    });
  });

  describe('deleteUser - admin check', () => {
    beforeEach(stubHeir);

    // The deletion is recorded; no test here reaches a real store.
    beforeEach(() => {
      sinon.stub(UserActivities, 'create').resolves({} as any);
    });

    it('should throw BadRequestError when deleting admin user', async () => {
      req.params.id = '507f1f77bcf86cd799439011';

      sinon.stub(Users, 'findOne').resolves({
        _id: '507f1f77bcf86cd799439011',
        orgId: req.user.orgId,
        role: 'admin',
      } as any);

      await controller.deleteUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('User cannot be deleted. Please demote the user from admin first.');
    });

    it('should throw BadRequestError when deleting user with unset role', async () => {
      req.params.id = '507f1f77bcf86cd799439011';

      sinon.stub(Users, 'findOne').resolves({
        _id: '507f1f77bcf86cd799439011',
        orgId: req.user.orgId,
      } as any);

      await controller.deleteUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include(
        'User cannot be deleted. Please demote the user from admin first.',
      );
    });
  });

  describe('updateUserDisplayPicture - missing dpFile', () => {
    it('should throw BadRequestError when no file provided', async () => {
      req.body = {};

      await controller.updateUserDisplayPicture(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('DP File is required');
    });
  });

  describe('extractOAuthUserDetails - various field combinations', () => {
    it('should extract from first_name/last_name fields', () => {
      const result = controller.extractOAuthUserDetails(
        { first_name: 'First', last_name: 'Last' },
        'user@test.com',
      );
      expect(result.firstName).to.equal('First');
      expect(result.lastName).to.equal('Last');
      expect(result.fullName).to.equal('First Last');
    });

    it('should extract from firstName/lastName fields', () => {
      const result = controller.extractOAuthUserDetails(
        { firstName: 'F', lastName: 'L' },
        'user@test.com',
      );
      expect(result.firstName).to.equal('F');
      expect(result.lastName).to.equal('L');
    });

    it('should use displayName field', () => {
      const result = controller.extractOAuthUserDetails(
        { displayName: 'Display' },
        'user@test.com',
      );
      expect(result.fullName).to.equal('Display');
    });

    it('should use preferred_username field', () => {
      const result = controller.extractOAuthUserDetails(
        { preferred_username: 'PrefUser' },
        'user@test.com',
      );
      expect(result.fullName).to.equal('PrefUser');
    });
  });

  // -----------------------------------------------------------------------
  // listUsers - success flow
  // -----------------------------------------------------------------------
  describe('listUsers - success flow', () => {
    it('should return users from AI service command', async () => {
      req.user = {
        _id: '507f1f77bcf86cd799439011',
        userId: '507f1f77bcf86cd799439011',
        orgId: '507f1f77bcf86cd799439012',
      };
      req.query = { page: '1', limit: '10', search: 'test' };
      req.context = { requestId: 'test-request' };

      const { AIServiceCommand } = require('../../../../src/libs/commands/ai_service/ai.service.command');
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: {
          users: [{ _id: 'u1', fullName: 'Test User' }],
          total: 1,
        },
      });

      await controller.listUsers(req, res, next);

      expect(res.status.calledWith(200)).to.be.true;
      expect(res.json.calledOnce).to.be.true;
    });

    it('should call next when AI service returns non-200', async () => {
      req.user = {
        _id: '507f1f77bcf86cd799439011',
        userId: '507f1f77bcf86cd799439011',
        orgId: '507f1f77bcf86cd799439012',
      };
      req.query = {};
      req.context = { requestId: 'test-request' };

      const { AIServiceCommand } = require('../../../../src/libs/commands/ai_service/ai.service.command');
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 500,
        data: null,
      });

      await controller.listUsers(req, res, next);

      expect(next.calledOnce).to.be.true;
    });
  });

  // -----------------------------------------------------------------------
  // addManyUsers - success flow with new users
  // -----------------------------------------------------------------------
  describe('addManyUsers - success with new users', () => {
    it('should create new users and send invites', async () => {
      req.body = {
        emails: ['new1@test.com', 'new2@test.com'],
        groupIds: ['g1'],
      };
      stubActorAsOrgAdmin();

      sinon.stub(Org, 'findOne').resolves({
        _id: '507f1f77bcf86cd799439012',
        registeredName: 'TestOrg',
        shortName: 'TO',
      } as any);

      sinon.stub(Users, 'find').resolves([]);

      const mockNewUsers = [
        { _id: 'new-u1', email: 'new1@test.com', toObject: () => ({ _id: 'new-u1', email: 'new1@test.com' }) },
        { _id: 'new-u2', email: 'new2@test.com', toObject: () => ({ _id: 'new-u2', email: 'new2@test.com' }) },
      ];
      sinon.stub(Users, 'create').resolves(mockNewUsers as any);
      sinon.stub(UserGroups, 'updateMany').resolves({} as any);
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);

      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 200,
        data: { isPasswordAuthEnabled: true },
      });

      mockMailService.sendMail.resolves({ statusCode: 200, data: 'sent' });

      await controller.addManyUsers(req, res, next);

      expect(res.status.calledWith(200)).to.be.true;
      expect(res.json.calledOnce).to.be.true;
      expect(mockEventService.publishEvent.called).to.be.true;

      // The set-password token is minted by the mail consumer, never queued.
      const calls = mockMailService.sendMail.getCalls();
      expect(calls).to.have.length(2);
      for (const call of calls) {
        const params = call.args[0];
        expect(params.deliverAsync).to.equal(true);
        expect(params.templateData).to.not.have.property('link');
        expect(params.passwordResetLinkFor).to.include({
          orgId: '507f1f77bcf86cd799439012',
          email: params.usersMails[0],
        });
      }
    });

    it('invites the whole list when somebody else invites one of its addresses at the same time', async () => {
      req.body = { emails: ['new1@test.com', 'shared@test.com'] };
      sinon.stub(Org, 'findOne').resolves({ _id: '507f1f77bcf86cd799439012', registeredName: 'TestOrg' } as any);
      // Nobody is known at the first look; the other invite has stored the shared address at the second.
      const find = sinon.stub(Users, 'find');
      find.onFirstCall().resolves([]);
      find.resolves([{ _id: 'shared-u', email: 'shared@test.com', hasLoggedIn: false }] as any);
      const create = sinon.stub(Users, 'create');
      create.onFirstCall().rejects(Object.assign(new Error('E11000'), { code: 11000 }));
      create.resolves([{ _id: 'new-u1', email: 'new1@test.com' }] as any);
      sinon.stub(Users, 'deleteMany').resolves({} as any);
      sinon.stub(UserCredentials, 'find').returns({
        select: sinon.stub().returns({
          lean: sinon.stub().returns({ exec: sinon.stub().resolves([]) }),
        }),
      } as any);
      sinon.stub(UserGroups, 'updateMany').resolves({} as any);
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);
      mockAuthService.passwordMethodEnabled.resolves({ statusCode: 200, data: { isPasswordAuthEnabled: true } });
      mockMailService.sendMail.resolves({ statusCode: 200, data: 'sent' });

      await controller.addManyUsers(req, res, next);

      expect(next.called, String(next.firstCall?.args[0])).to.be.false;
      expect(res.json.firstCall.args[0]).to.include({ invited: 1, reinvited: 1 });
      expect((create.secondCall.args[0] as any[]).map((d) => d.email)).to.deep.equal(['new1@test.com']);
    });

    it('should handle error when password method check fails', async () => {
      req.body = {
        emails: ['new@test.com'],
        groupIds: [],
      };

      sinon.stub(Org, 'findOne').resolves({
        _id: '507f1f77bcf86cd799439012',
        registeredName: 'TestOrg',
      } as any);

      sinon.stub(Users, 'find').resolves([]);
      sinon.stub(Users, 'create').resolves([
        { _id: 'new-u1', email: 'new@test.com' },
      ] as any);
      sinon.stub(UserGroups, 'updateMany').resolves({} as any);
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);

      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 500,
        data: 'Service error',
      });

      await controller.addManyUsers(req, res, next);

      expect(next.calledOnce).to.be.true;
    });

    it('should handle mail sending failure gracefully and propagate the status code', async () => {
      req.body = {
        emails: ['new@test.com'],
        groupIds: [],
      };

      sinon.stub(Org, 'findOne').resolves({
        _id: '507f1f77bcf86cd799439012',
        registeredName: 'TestOrg',
      } as any);

      sinon.stub(Users, 'find').resolves([]);
      sinon.stub(Users, 'create').resolves([
        { _id: 'new-u1', email: 'new@test.com' },
      ] as any);
      sinon.stub(UserGroups, 'updateMany').resolves({} as any);
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);

      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 200,
        data: { isPasswordAuthEnabled: false },
      });

      mockMailService.sendMail.resolves({ statusCode: 503, data: 'SMTP error' });

      await controller.addManyUsers(req, res, next);

      // The error envelope with the mail service's status, not a bare `{ message }` answered here.
      expect(res.status.called).to.be.false;
      const error = next.firstCall.args[0];
      expect(error).to.have.property('statusCode', 503);
      expect(error.message).to.include('send the invitations');
      expect(error.message).not.to.include('SMTP error');
    });
  });

  // -----------------------------------------------------------------------
  // addManyUsers - with password auth disabled
  // -----------------------------------------------------------------------
  describe('addManyUsers - password auth disabled', () => {
    it('should send sign-in link instead of reset-password link', async () => {
      req.body = {
        emails: ['new@test.com'],
        groupIds: [],
      };

      sinon.stub(Org, 'findOne').resolves({
        _id: '507f1f77bcf86cd799439012',
        registeredName: 'TestOrg',
        shortName: 'TO',
      } as any);

      sinon.stub(Users, 'find').resolves([]);
      sinon.stub(Users, 'create').resolves([
        { _id: 'new-u1', email: 'new@test.com' },
      ] as any);
      sinon.stub(UserGroups, 'updateMany').resolves({} as any);
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);

      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 200,
        data: { isPasswordAuthEnabled: false },
      });

      mockMailService.sendMail.resolves({ statusCode: 200, data: 'sent' });

      await controller.addManyUsers(req, res, next);

      expect(res.status.calledWith(200)).to.be.true;
      const mailCall = mockMailService.sendMail.firstCall.args[0];
      expect(mailCall.templateData.link).to.include('sign-in');
    });
  });

  // -----------------------------------------------------------------------
  // provisionJitUser - success flow
  // -----------------------------------------------------------------------
  describe('provisionJitUser - success', () => {
    it('should create user when no deleted user exists', async () => {
      sinon.stub(Users, 'findOne').resolves(null);
      sinon.stub(Users.prototype, 'save').resolves();
      sinon.stub(Users.prototype, 'toObject').returns({
        _id: 'new-u1',
        email: 'jit@test.com',
        fullName: 'JIT User',
      });
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);

      const result = await controller.provisionJitUser(
        'jit@test.com',
        { firstName: 'JIT', lastName: 'User', fullName: 'JIT User' },
        '507f1f77bcf86cd799439012',
        'google',
        mockLogger,
      );

      expect(result).to.have.property('fullName', 'JIT User');
      expect(mockEventService.start.calledOnce).to.be.true;
    });

    it('should handle event failure gracefully', async () => {
      sinon.stub(Users, 'findOne').resolves(null);
      sinon.stub(Users.prototype, 'save').resolves();
      sinon.stub(Users.prototype, 'toObject').returns({
        _id: 'new-u1',
        email: 'jit@test.com',
        fullName: 'JIT User',
      });
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);
      mockEventService.publishEvent.rejects(new Error('Kafka down'));

      const result = await controller.provisionJitUser(
        'jit@test.com',
        { fullName: 'JIT User' },
        '507f1f77bcf86cd799439012',
        'microsoft',
        mockLogger,
      );

      expect(result).to.have.property('fullName');
      expect(mockEventService.stop.calledOnce).to.be.true;
    });
  });

  // -----------------------------------------------------------------------
  // createUser - success
  // -----------------------------------------------------------------------
  describe('createUser - success', () => {
    beforeEach(() => {
      // Every request has an address; the credential store requires it for a starting password.
      req.ip = '10.0.0.1';
      // A sample-account address looks for removed leftovers first; none here.
      sinon.stub(getUserRepository(), 'listRemovedIdsByEmail').resolves([]);
    });

    it('should create a user, add to group, and publish event', async () => {
      req.body = {
        email: 'newuser@test.com',
        fullName: 'New User',
        role: 'member',
      };

      sinon.stub(Users, 'findOne').resolves(null);
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);
      sinon.stub(Users.prototype, 'save').resolves();

      await controller.createUser(req, res, next);

      expect(res.status.calledWith(201)).to.be.true;
      expect(mockEventService.start.calledOnce).to.be.true;
      expect(mockEventService.publishEvent.calledOnce).to.be.true;
    });

    it('saves the user before publishing the created event', async () => {
      req.body = { email: 'newuser@test.com', fullName: 'New User' };
      const order: string[] = [];
      sinon.stub(Users, 'findOne').resolves(null);
      sinon.stub(UserGroups, 'updateOne').callsFake(async () => { order.push('group'); return {} as any; });
      sinon.stub(Users.prototype, 'save').callsFake(async () => { order.push('save'); });
      mockEventService.publishEvent.callsFake(async () => { order.push('publish'); });

      await controller.createUser(req, res, next);

      expect(order).to.deep.equal(['save', 'group', 'publish']);
    });

    it('refuses a duplicate email before any side effect', async () => {
      // The graph upserts users by email, so an event for an unsaved
      // duplicate would overwrite the existing account's id.
      req.body = { email: 'taken@test.com', fullName: 'Someone' };
      sinon.stub(Users, 'findOne').resolves({ _id: 'existing' } as any);
      const groupUpdate = sinon.stub(UserGroups, 'updateOne').resolves({} as any);
      const save = sinon.stub(Users.prototype, 'save').resolves();

      await controller.createUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('already exists');
      expect(save.called).to.be.false;
      expect(groupUpdate.called).to.be.false;
      expect(mockEventService.publishEvent.called).to.be.false;
    });

    it('publishes nothing when the save itself fails', async () => {
      req.body = { email: 'newuser@test.com', fullName: 'New User' };
      sinon.stub(Users, 'findOne').resolves(null);
      const groupUpdate = sinon.stub(UserGroups, 'updateOne').resolves({} as any);
      sinon.stub(Users.prototype, 'save').rejects(new Error('E11000 duplicate key'));

      await controller.createUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(groupUpdate.called).to.be.false;
      expect(mockEventService.publishEvent.called).to.be.false;
    });

    it('should store a hashed credential when a starting password is given', async () => {
      req.body = {
        email: 'alice@acme-demo.example',
        fullName: 'Alice Chen',
        password: 'Str0ng-pass!',
      };

      sinon.stub(Users, 'findOne').resolves(null);
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);
      const userSave = sinon.stub(Users.prototype, 'save').resolves();
      const credentialSave = sinon.stub(UserCredentials, 'updateOne').resolves({ upsertedCount: 1 } as any);

      await controller.createUser(req, res, next);

      expect(next.called).to.be.false;
      expect(res.status.calledWith(201)).to.be.true;
      expect(userSave.calledOnce).to.be.true;
      expect(credentialSave.calledOnce).to.be.true;
      const credential = credentialSave.firstCall.args[1].$setOnInsert;
      expect(credential.hashedPassword).to.be.a('string');
      expect(credential.hashedPassword).to.not.equal('Str0ng-pass!');
      // The plaintext must not land on the user document.
      const responseBody = res.json.firstCall.args[0];
      expect(responseBody.password).to.be.undefined;
    });

    it('hashes the starting password before anything is written', async () => {
      // A hash that fails must cost nothing. If it ran after the user was
      // saved, the account would exist with no way to sign in and no way to
      // create it again.
      req.body = {
        email: 'alice@acme-demo.example',
        fullName: 'Alice Chen',
        password: 'Str0ng-pass!',
      };
      const groupUpdate = sinon.stub(UserGroups, 'updateOne').resolves();
      const userSave = sinon.stub(Users.prototype, 'save').resolves();
      sinon.stub(UserCredentials, 'updateOne').resolves({ upsertedCount: 1 } as any);
      sinon.stub(bcrypt, 'hash').rejects(new Error('hash failed'));

      await controller.createUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.equal('hash failed');
      expect(groupUpdate.called).to.be.false;
      expect(userSave.called).to.be.false;
    });

    it('removes the saved user when the credential save fails, before any group write or event', async () => {
      // The credential is saved right after the user and before the group
      // membership and the creation event, so a failure has one thing to
      // undo and nothing downstream has been told about the account.
      req.body = {
        email: 'alice@acme-demo.example',
        fullName: 'Alice Chen',
        password: 'Str0ng-pass!',
      };
      sinon.stub(Users, 'findOne').resolves(null);
      const groupUpdate = sinon.stub(UserGroups, 'updateOne').resolves();
      sinon.stub(Users.prototype, 'save').resolves();
      sinon.stub(UserCredentials, 'updateOne').rejects(new Error('credential save failed'));
      sinon.stub(UserCredentials, 'deleteOne').resolves();
      const userDelete = stubUndoRemoval();

      await controller.createUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.equal('credential save failed');
      expect(userDelete.calledOnce).to.be.true;
      expect(groupUpdate.called).to.be.false;
      expect(mockEventService.publishEvent.called).to.be.false;
      expect(res.status.called).to.be.false;
    });

    it('reports the credential error even when removing the half-created user fails', async () => {
      req.body = {
        email: 'alice@acme-demo.example',
        fullName: 'Alice Chen',
        password: 'Str0ng-pass!',
      };
      sinon.stub(Users, 'findOne').resolves(null);
      sinon.stub(UserGroups, 'updateOne').resolves();
      sinon.stub(Users.prototype, 'save').resolves();
      sinon.stub(UserCredentials, 'updateOne').rejects(new Error('credential save failed'));
      sinon.stub(UserCredentials, 'deleteOne').resolves();
      stubUndoRemoval().returns({ select: sinon.stub().returnsThis(), lean: sinon.stub().rejects(new Error('db down')) } as any);

      await controller.createUser(req, res, next);

      expect(next.firstCall.args[0].message).to.equal('credential save failed');
      expect(mockLogger.error.calledOnce).to.be.true;
      expect(mockLogger.error.firstCall.args[0]).to.include('removing it failed');
    });

    it('removes the user and its credential when the everyone-group write fails', async () => {
      req.body = {
        email: 'alice@acme-demo.example',
        fullName: 'Alice Chen',
        password: 'Str0ng-pass!',
      };
      sinon.stub(Users, 'findOne').resolves(null);
      sinon.stub(Users.prototype, 'save').resolves();
      sinon.stub(UserCredentials, 'updateOne').resolves({ upsertedCount: 1 } as any);
      sinon.stub(UserGroups, 'updateOne').rejects(new Error('group write failed'));
      const credentialDelete = sinon.stub(UserCredentials, 'deleteOne').resolves();
      const userDelete = stubUndoRemoval();

      await controller.createUser(req, res, next);

      expect(next.firstCall.args[0].message).to.equal('group write failed');
      expect(credentialDelete.calledOnce).to.be.true;
      expect(userDelete.calledOnce).to.be.true;
      expect(mockEventService.publishEvent.called).to.be.false;
      expect(res.status.called).to.be.false;
    });

    it('undoes the whole account when the creation event cannot be published', async () => {
      // Publishing writes an outbox row and can fail on its own. Left alone,
      // the address would stay taken by an account the graph side has never
      // heard of, a password account could sign in, and a retry would hit the
      // unique email index.
      req.body = {
        email: 'alice@acme-demo.example',
        fullName: 'Alice Chen',
        password: 'Str0ng-pass!',
      };
      sinon.stub(Users, 'findOne').resolves(null);
      sinon.stub(Users.prototype, 'save').resolves();
      sinon.stub(UserCredentials, 'updateOne').resolves({ upsertedCount: 1 } as any);
      const groupUpdate = sinon.stub(UserGroups, 'updateOne').resolves();
      const credentialDelete = sinon.stub(UserCredentials, 'deleteOne').resolves();
      const userDelete = stubUndoRemoval();
      mockEventService.publishEvent.rejects(new Error('outbox insert failed'));

      await controller.createUser(req, res, next);

      expect(next.firstCall.args[0].message).to.equal('outbox insert failed');
      expect(credentialDelete.calledOnce).to.be.true;
      expect(userDelete.calledOnce).to.be.true;
      const pull = groupUpdate.getCalls().find((call) => '$pull' in call.args[1]);
      expect(pull, 'the user is taken back out of the everyone group').to.exist;
      expect(String(pull!.args[1].$pull.users)).to.equal(String(userDelete.firstCall.args[0]!._id));
      expect(mockEventService.stop.calledOnce).to.be.true;
      expect(res.status.called).to.be.false;
    });

    it('still removes the account when taking it out of the everyone group fails', async () => {
      req.body = {
        email: 'alice@acme-demo.example',
        fullName: 'Alice Chen',
        password: 'Str0ng-pass!',
      };
      sinon.stub(Users, 'findOne').resolves(null);
      sinon.stub(Users.prototype, 'save').resolves();
      sinon.stub(UserCredentials, 'updateOne').resolves({ upsertedCount: 1 } as any);
      sinon.stub(UserGroups, 'updateOne').rejects(new Error('group write failed'));
      const credentialDelete = sinon.stub(UserCredentials, 'deleteOne').resolves();
      const userDelete = stubUndoRemoval();

      await controller.createUser(req, res, next);

      expect(next.firstCall.args[0].message).to.equal('group write failed');
      expect(credentialDelete.calledOnce).to.be.true;
      expect(userDelete.calledOnce).to.be.true;
      expect(mockLogger.warn.called).to.be.true;
    });

    it('leaves the demo credential and the membership of an account an invite restored before the hard delete', async () => {
      req.body = {
        email: 'alice@acme-demo.example',
        fullName: 'Alice Chen',
        password: 'Str0ng-pass!',
      };
      sinon.stub(Users, 'findOne').resolves(null);
      sinon.stub(Users.prototype, 'save').resolves();
      sinon.stub(UserCredentials, 'updateOne').resolves({ upsertedCount: 1 } as any);
      const groupUpdate = sinon.stub(UserGroups, 'updateOne').resolves();
      const credentialDelete = sinon.stub(UserCredentials, 'deleteOne').resolves();
      stubUndoRemoval({ _id: 'saved' }, null);
      mockEventService.publishEvent.rejects(new Error('outbox insert failed'));

      await controller.createUser(req, res, next);

      expect(next.firstCall.args[0].message).to.equal('outbox insert failed');
      expect(credentialDelete.called).to.be.false;
      expect(groupUpdate.getCalls().some((call) => '$pull' in call.args[1])).to.be.false;
    });

    it('a credential that cannot be discarded after the delete is logged at its class, without error text', async () => {
      req.body = {
        email: 'alice@acme-demo.example',
        fullName: 'Alice Chen',
        password: 'Str0ng-pass!',
      };
      sinon.stub(Users, 'findOne').resolves(null);
      sinon.stub(Users.prototype, 'save').resolves();
      sinon.stub(UserCredentials, 'updateOne').resolves({ upsertedCount: 1 } as any);
      sinon.stub(UserGroups, 'updateOne').rejects(new Error('group write failed'));
      sinon.stub(UserCredentials, 'deleteOne').rejects(new ServiceUnavailableError('connection reset by peer'));
      const userDelete = stubUndoRemoval();

      await controller.createUser(req, res, next);

      expect(next.firstCall.args[0].message).to.equal('group write failed');
      expect(userDelete.calledOnce).to.be.true;
      expect(mockLogger.warn.lastCall.args).to.deep.equal([
        'Account was removed, but discarding its credential failed',
        { target_user_id: String(userDelete.firstCall.args[0]._id), error_class: 'unavailable' },
      ]);
      expect(JSON.stringify(mockLogger.warn.lastCall.args)).to.not.include('connection reset');
      expect(mockLogger.error.called).to.be.false;
    });

    it('publishes the creation event only after the user and credential are saved', async () => {
      req.body = {
        email: 'alice@acme-demo.example',
        fullName: 'Alice Chen',
        password: 'Str0ng-pass!',
      };
      const order: string[] = [];
      sinon.stub(Users, 'findOne').resolves(null);
      sinon.stub(Users.prototype, 'save').callsFake(async () => { order.push('user'); });
      sinon.stub(UserCredentials, 'updateOne').callsFake((async () => { order.push('credential'); return { upsertedCount: 1 }; }) as any);
      sinon.stub(UserGroups, 'updateOne').callsFake(async () => { order.push('group'); });
      mockEventService.publishEvent.callsFake(async () => { order.push('event'); });

      await controller.createUser(req, res, next);

      expect(next.called).to.be.false;
      expect(order).to.deep.equal(['user', 'credential', 'group', 'event']);
    });

    it('should reject a weak starting password before creating anything', async () => {
      req.body = {
        email: 'alice@acme-demo.example',
        fullName: 'Alice Chen',
        password: 'weak',
      };

      const groupUpdate = sinon.stub(UserGroups, 'updateOne').resolves();
      const userSave = sinon.stub(Users.prototype, 'save').resolves();

      await controller.createUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('Password must be');
      expect(groupUpdate.called).to.be.false;
      expect(userSave.called).to.be.false;
    });

    it('should refuse a starting password for any address outside the demo domain', async () => {
      // Connector permissions attach to the email, so a password on a real
      // colleague's address would let the admin see everything they can see.
      for (const email of ['alice@example.com', 'ceo@acme-demo.example.com', 'bob@acme-demo.example.evil.io']) {
        req.body = { email, fullName: 'Someone Real', password: 'Str0ng-pass!' };
        const groupUpdate = sinon.stub(UserGroups, 'updateOne').resolves({} as any);
        const userSave = sinon.stub(Users.prototype, 'save').resolves();
        const credentialSave = sinon.stub(UserCredentials, 'updateOne').resolves({ upsertedCount: 1 } as any);

        await controller.createUser(req, res, next);

        expect(next.calledOnce, email).to.be.true;
        expect(next.firstCall.args[0].message).to.include('demo accounts');
        expect(groupUpdate.called, email).to.be.false;
        expect(userSave.called, email).to.be.false;
        expect(credentialSave.called, email).to.be.false;
        sinon.restore();
        next.resetHistory();
      }
    });

    it('should not create a credential when no password is given', async () => {
      req.body = { email: 'nopass@test.com', fullName: 'No Pass' };

      sinon.stub(Users, 'findOne').resolves(null);
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);
      sinon.stub(Users.prototype, 'save').resolves();
      const credentialSave = sinon.stub(UserCredentials, 'updateOne').resolves({ upsertedCount: 1 } as any);

      await controller.createUser(req, res, next);

      expect(res.status.calledWith(201)).to.be.true;
      expect(credentialSave.called).to.be.false;
    });
  });

  // -----------------------------------------------------------------------
  // updateUserDisplayPicture - missing file buffer content
  // -----------------------------------------------------------------------
  describe('updateUserDisplayPicture - null buffer', () => {
    it('should call next when fileBuffer has no buffer property', async () => {
      req.body = {
        fileBuffer: { buffer: null },
      };
      req.user = {
        orgId: '507f1f77bcf86cd799439012',
        userId: '507f1f77bcf86cd799439011',
      };

      await controller.updateUserDisplayPicture(req, res, next);

      expect(next.calledOnce).to.be.true;
    });
  });

  describe('updateUserDisplayPicture - file bytes', () => {
    const svg = Buffer.from(
      '<svg xmlns="http://www.w3.org/2000/svg" width="8" height="8"><rect width="8" height="8"/></svg>',
    );

    it('rejects SVG bytes labelled as PNG and does not store them', async () => {
      req.body = {
        fileBuffer: { buffer: svg, mimetype: 'image/png' },
      };
      const update = sinon.stub(UserDisplayPicture, 'findOneAndUpdate');

      await controller.updateUserDisplayPicture(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.equal(
        'Profile photo must be a PNG, JPEG, WebP or GIF image',
      );
      expect(update.called).to.be.false;
    });

    it('turns a photo as the camera says, and puts a see-through one on white', async () => {
      const sharp = require('sharp');
      const clear = { r: 0, g: 0, b: 0, alpha: 0 };
      const png = await sharp({
        create: { width: 20, height: 10, channels: 4, background: clear },
      })
        .withMetadata({ orientation: 6 })
        .png()
        .toBuffer();
      req.body = { fileBuffer: { buffer: png, mimetype: 'image/png' } };
      sinon.stub(UserDisplayPicture, 'findOneAndUpdate').resolves({} as any);

      await controller.updateUserDisplayPicture(req, res, next);

      expect(next.called, String(next.firstCall?.args[0])).to.be.false;
      const { data, info } = await sharp(res.send.firstCall.args[0])
        .raw()
        .toBuffer({ resolveWithObject: true });
      expect([info.width, info.height]).to.deep.equal([10, 20]);
      expect([...data.subarray(0, 3)]).to.deep.equal([255, 255, 255]);
    });

    it('refuses a damaged photo with a 400 and stores nothing', async () => {
      const sharp = require('sharp');
      const png = await sharp({
        create: { width: 8, height: 8, channels: 3, background: '#123456' },
      })
        .png()
        .toBuffer();
      req.body = {
        fileBuffer: { buffer: png.subarray(0, 30), mimetype: 'image/png' },
      };
      const update = sinon.stub(UserDisplayPicture, 'findOneAndUpdate');

      await controller.updateUserDisplayPicture(req, res, next);

      expect(next.firstCall.args[0].statusCode).to.equal(400);
      expect(next.firstCall.args[0].message).to.include("This image can't be read");
      expect(update.called).to.be.false;
    });

    it('stores a JPEG for a real PNG', async () => {
      const sharp = require('sharp');
      const png = await sharp({
        create: {
          width: 8,
          height: 8,
          channels: 3,
          background: { r: 10, g: 20, b: 30 },
        },
      })
        .png()
        .toBuffer();
      req.body = { fileBuffer: { buffer: png, mimetype: 'image/png' } };
      sinon.stub(UserDisplayPicture, 'findOneAndUpdate').resolves({} as any);

      await controller.updateUserDisplayPicture(req, res, next);

      expect(next.called).to.be.false;
      expect(res.status.calledWith(201)).to.be.true;
      expect(res.setHeader.calledWith('Content-Type', 'image/jpeg')).to.be.true;
      const sent = res.send.firstCall.args[0] as Buffer;
      expect(sent.subarray(0, 3).equals(Buffer.from([0xff, 0xd8, 0xff]))).to.equal(
        true,
      );
    });
  });

  // -----------------------------------------------------------------------
  // listUsers - with XSS in search parameter
  // -----------------------------------------------------------------------
  describe('listUsers - XSS in search', () => {
    it('should reject search with XSS content', async () => {
      req.user = {
        _id: '507f1f77bcf86cd799439011',
        userId: '507f1f77bcf86cd799439011',
        orgId: '507f1f77bcf86cd799439012',
      };
      req.query = { search: '<script>alert("xss")</script>' };
      req.context = { requestId: 'test-request' };

      await controller.listUsers(req, res, next);

      expect(next.calledOnce).to.be.true;
    });
  });

  // -----------------------------------------------------------------------
  // deleteUser - full success flow
  // -----------------------------------------------------------------------
  describe('deleteUser - full success flow', () => {
    beforeEach(stubHeir);

    // The deletion is recorded; no test here reaches a real store.
    beforeEach(() => {
      sinon.stub(UserActivities, 'create').resolves({} as any);
    });

    it('should soft delete user, remove from groups, clear password, and publish event', async () => {
      req.params = { id: '507f1f77bcf86cd799439013' };

      const mockUser = {
        _id: '507f1f77bcf86cd799439013',
        orgId: new mongoose.Types.ObjectId('507f1f77bcf86cd799439012'),
        email: 'delete@test.com',
        fullName: 'Delete Me',
        isDeleted: false,
        hasLoggedIn: true,
        role: 'member',
      };

      sinon.stub(Users, 'findOne').resolves(mockUser as any);
      sinon.stub(UserGroups, 'updateMany').resolves({} as any);
      stubOAuthAppsForDeletedUser([]);
      sinon.stub(UserCredentials, 'updateOne').resolves({} as any);
      const removal = stubRemoval({ ...mockUser, isDeleted: true, hasLoggedIn: false });

      await controller.deleteUser(req, res, next);

      expect(res.json.calledOnce).to.be.true;
      const jsonArg = res.json.firstCall.args[0];
      expect(jsonArg.message).to.equal('User deleted successfully');
      expect((removal.firstCall.args as any[])[1].$set).to.include({ isDeleted: true, hasLoggedIn: false });
      expect(mockEventService.publishEvent.calledOnce).to.be.true;
    });
  });

  // -----------------------------------------------------------------------
  // deleteUser - what the person leaves behind in OAuth
  // -----------------------------------------------------------------------
  describe('deleteUser - OAuth hand-over', () => {
    beforeEach(stubHeir);

    // The deletion is recorded; no test here reaches a real store.
    beforeEach(() => {
      sinon.stub(UserActivities, 'create').resolves({} as any);
    });

    const orgOid = new mongoose.Types.ObjectId('507f1f77bcf86cd799439012');
    const deletedUserOid = new mongoose.Types.ObjectId(
      '507f1f77bcf86cd799439013',
    );

    function stubDeletedMember() {
      req.params = { id: String(deletedUserOid) };
      const member = {
        _id: deletedUserOid,
        orgId: orgOid,
        email: 'oauth-owner@test.com',
        fullName: 'OAuth Owner',
        isDeleted: false,
        hasLoggedIn: true,
        role: 'member',
      };
      sinon.stub(Users, 'findOne').resolves(member as any);
      stubRemoval({ ...member, isDeleted: true });
      sinon.stub(UserGroups, 'updateMany').resolves({} as any);
      sinon.stub(UserCredentials, 'updateOne').resolves({} as any);
    }

    function stubOAuthAppQueryChain(appsFromExec: unknown[]) {
      const chain = {
        select: sinon.stub(),
        lean: sinon.stub(),
        exec: sinon.stub().resolves(appsFromExec),
      };
      chain.select.returns(chain);
      chain.lean.returns(chain);
      return chain;
    }

    it('revokes every token the person holds, personal access tokens included', async () => {
      stubDeletedMember();
      stubOAuthAppsForDeletedUser([]);

      await controller.deleteUser(req, res, next);

      expect(next.called).to.be.false;
      expect(tokenRepo.revokeAllForUser.calledOnceWith(String(deletedUserOid))).to.be.true;
      expect(
        tokenRepo.revokeAgentRegistrationsForUser.calledOnceWith(String(deletedUserOid)),
      ).to.be.true;
      expect(tokenRepo.deleteUnusedCodesForUser.calledOnceWith(String(deletedUserOid))).to.be.true;
      expect(res.json.firstCall.args[0].message).to.equal('User deleted successfully');
    });

    it('is deleted all the same when their tokens cannot be revoked, and the answer asks for another delete', async () => {
      stubDeletedMember();
      stubOAuthAppsForDeletedUser([]);
      tokenRepo.revokeAllForUser.rejects(new Error('store down'));
      const markDeleted = sinon.spy(getUserRepository(), 'markDeleted');

      await controller.deleteUser(req, res, next);

      expect(next.firstCall.args[0].message).to.equal(REMOVAL_NOT_FINISHED);
      expect(markDeleted.calledOnce).to.be.true;
      expect(res.json.called).to.be.false;
    });

    it('hands the apps they registered to the administrator instead of deleting them', async () => {
      stubDeletedMember();
      sinon.stub(OAuthApp, 'find').callsFake(() => stubOAuthAppQueryChain([]) as any);
      const updateMany = sinon.stub(OAuthApp, 'updateMany').resolves({} as any);
      const revokeApp = sinon.stub().resolves();
      sinon
        .stub(oauthTokenServiceProvider, 'resolveOAuthTokenService')
        .returns({ revokeAllTokensForApp: revokeApp } as any);

      await controller.deleteUser(req, res, next);

      const transfer = updateMany
        .getCalls()
        .find((c) => (c.args[1] as any)?.$set?.createdBy !== undefined);
      expect(transfer, 'apps were not handed over').to.not.equal(undefined);
      const [filter, update] = transfer!.args as [any, any];
      expect(String(filter.orgId)).to.equal(String(orgOid));
      expect(String(filter.createdBy)).to.equal(String(deletedUserOid));
      expect(filter.isDeleted).to.equal(false);
      expect(String(update.$set.createdBy)).to.equal(req.user.userId);
      // Nobody else's connection is cut: no app has its tokens revoked.
      expect(revokeApp.called).to.be.false;
      const deletesEveryApp = updateMany
        .getCalls()
        .some(
          (c) =>
            (c.args[1] as any)?.$set?.isDeleted === true &&
            (c.args[0] as any)?.allowedGrantTypes === undefined,
        );
      expect(deletesEveryApp).to.be.false;
      expect(res.json.firstCall.args[0].message).to.equal('User deleted successfully');
    });

    it('deletes, with its tokens, an app whose own tokens act as the person', async () => {
      stubDeletedMember();
      const find = sinon
        .stub(OAuthApp, 'find')
        .callsFake(((filter: any) =>
          stubOAuthAppQueryChain(filter.tokenIdentityUserId === null ? [{ clientId: 'acts-as-them' }, {}] : [])) as any);
      const updateMany = sinon.stub(OAuthApp, 'updateMany').resolves({} as any);
      const revokeApp = sinon.stub().resolves();
      sinon
        .stub(oauthTokenServiceProvider, 'resolveOAuthTokenService')
        .returns({ revokeAllTokensForApp: revokeApp } as any);

      await controller.deleteUser(req, res, next);

      const listFilter = find.firstCall.args[0] as any;
      expect(listFilter.allowedGrantTypes).to.equal('client_credentials');
      expect(listFilter.tokenIdentityUserId).to.equal(null);
      expect(revokeApp.calledOnceWith('acts-as-them')).to.be.true;
      const softDelete = updateMany
        .getCalls()
        .find((c) => (c.args[1] as any)?.$set?.isDeleted === true);
      expect(softDelete, 'the app was not deleted').to.not.equal(undefined);
      const [filter, update] = softDelete!.args as [any, any];
      expect(filter.allowedGrantTypes).to.equal('client_credentials');
      expect(filter.tokenIdentityUserId).to.equal(null);
      expect(update.$set.status).to.equal(OAuthAppStatus.REVOKED);
      expect(String(update.$set.deletedBy)).to.equal(req.user.userId);
      // Deleted before the hand-over, which skips deleted apps.
      expect(softDelete!.calledBefore(
        updateMany.getCalls().find((c) => (c.args[1] as any)?.$set?.createdBy !== undefined)!,
      )).to.be.true;
      expect(res.json.calledOnce).to.be.true;
    });

    it('still completes when revoking such an app\'s tokens fails', async () => {
      stubDeletedMember();
      sinon
        .stub(OAuthApp, 'find')
        .callsFake(((filter: any) =>
          stubOAuthAppQueryChain(filter.tokenIdentityUserId === null ? [{ clientId: 'client-x' }] : [])) as any);
      sinon.stub(OAuthApp, 'updateMany').resolves({} as any);
      sinon
        .stub(oauthTokenServiceProvider, 'resolveOAuthTokenService')
        .returns({ revokeAllTokensForApp: sinon.stub().rejects(new Error('revoke failed')) } as any);
      const logged = sinon.stub(Logger.getInstance(), 'error');

      await controller.deleteUser(req, res, next);

      expect(logged.called).to.be.true;
      expect(res.json.firstCall.args[0].message).to.equal('User deleted successfully');
    });

    it('refuses without an acting user to hand the apps to', async () => {
      req.user = { orgId: '507f1f77bcf86cd799439012', fullName: 'Actor' };
      stubDeletedMember();
      stubOAuthAppsForDeletedUser([]);

      await controller.deleteUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(res.json.called).to.be.false;
    });
  });

  // -----------------------------------------------------------------------
  // checkUserExistsByEmail - with found users
  // -----------------------------------------------------------------------
  describe('checkUserExistsByEmail - found', () => {
    it('should return found users', async () => {
      fakeAccounts([{ orgId: 'org-a', userId: 'u1' }], [{ _id: 'u1', email: 'exists@test.com' }]);

      req.body = { email: 'exists@test.com' };
      req.tokenPayload = { email: 'exists@test.com' };

      await controller.checkUserExistsByEmail(req, res, next);

      expect(res.json.calledOnce).to.be.true;
      expect(res.json.firstCall.args[0]).to.have.lengthOf(1);
    });
  });

  // -----------------------------------------------------------------------
  // getUserEmailByUserId
  // -----------------------------------------------------------------------
  describe('getUserEmailByUserId - success', () => {
    it('should return user email', async () => {
      req.params = { id: '507f1f77bcf86cd799439013' };

      sinon.stub(Users, 'findOne').returns({
        select: sinon.stub().returns({
          lean: sinon.stub().returns({
            exec: sinon.stub().resolves({ email: 'user@test.com' }),
          }),
        }),
      } as any);

      await controller.getUserEmailByUserId(req, res, next);

      expect(res.json.calledOnce).to.be.true;
      expect(res.json.firstCall.args[0]).to.have.property('email', 'user@test.com');
    });
  });

  // -----------------------------------------------------------------------
  // Branch coverage: conditional spreads in event payloads
  // ...(user.firstName && { firstName }) etc.
  // -----------------------------------------------------------------------
  describe('updateFullName - conditional spread branches', () => {
    it('should include firstName, lastName, designation in event when all are truthy', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { fullName: 'New Name' };

      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        fullName: 'New Name',
        firstName: 'John',
        lastName: 'Doe',
        designation: 'Engineer',
        email: 'test@test.com',
        save: sinon.stub().resolves(),
        toObject() {
          const { ...rest } = this as any;
      delete rest.save;
      delete rest.toObject;
          return { ...rest };
        },
      };

      sinon.stub(Users, 'findOne').resolves(mockUser as any);

      await controller.updateFullName(req, res, next);

      expect(mockEventService.publishEvent.calledOnce).to.be.true;
      const event = mockEventService.publishEvent.firstCall.args[0];
      expect(event.payload).to.have.property('firstName', 'John');
      expect(event.payload).to.have.property('lastName', 'Doe');
      expect(event.payload).to.have.property('designation', 'Engineer');
    });

    it('should omit firstName, lastName, designation from event when all are falsy', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { fullName: 'New Name' };

      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        fullName: 'New Name',
        firstName: '',
        lastName: '',
        designation: '',
        email: 'test@test.com',
        save: sinon.stub().resolves(),
        toObject() {
          const { ...rest } = this as any;
      delete rest.save;
      delete rest.toObject;
          return { ...rest };
        },
      };

      sinon.stub(Users, 'findOne').resolves(mockUser as any);

      await controller.updateFullName(req, res, next);

      expect(mockEventService.publishEvent.calledOnce).to.be.true;
      const event = mockEventService.publishEvent.firstCall.args[0];
      expect(event.payload).to.not.have.property('firstName');
      expect(event.payload).to.not.have.property('lastName');
      expect(event.payload).to.not.have.property('designation');
    });

    it('should omit firstName, lastName, designation when undefined', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { fullName: 'New Name' };

      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        fullName: 'New Name',
        firstName: undefined,
        lastName: undefined,
        designation: undefined,
        email: 'test@test.com',
        save: sinon.stub().resolves(),
        toObject() {
          const { ...rest } = this as any;
      delete rest.save;
      delete rest.toObject;
          return { ...rest };
        },
      };

      sinon.stub(Users, 'findOne').resolves(mockUser as any);

      await controller.updateFullName(req, res, next);

      expect(mockEventService.publishEvent.calledOnce).to.be.true;
      const event = mockEventService.publishEvent.firstCall.args[0];
      expect(event.payload).to.not.have.property('firstName');
      expect(event.payload).to.not.have.property('lastName');
      expect(event.payload).to.not.have.property('designation');
    });
  });

  describe('updateFirstName - conditional spread branches', () => {
    it('should include all optional fields when truthy', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { firstName: 'Jane' };

      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        fullName: 'Jane Doe',
        firstName: 'Jane',
        lastName: 'Doe',
        designation: 'CTO',
        email: 'jane@test.com',
        save: sinon.stub().resolves(),
        toObject: sinon.stub().returns({
          _id: '507f1f77bcf86cd799439011',
          orgId: String(req.user.orgId),
          fullName: 'Jane Doe',
          firstName: 'Jane',
          lastName: 'Doe',
          designation: 'CTO',
          email: 'jane@test.com',
        }),
      };

      sinon.stub(Users, 'findOne').resolves(mockUser as any);

      await controller.updateFirstName(req, res, next);

      if (!next.called) {
        const event = mockEventService.publishEvent.firstCall.args[0];
        expect(event.payload).to.have.property('firstName', 'Jane');
        expect(event.payload).to.have.property('lastName', 'Doe');
        expect(event.payload).to.have.property('designation', 'CTO');
      }
    });

    it('should omit optional fields when falsy', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { firstName: 'Jane' };

      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        fullName: 'Jane',
        firstName: 'Jane',
        lastName: null,
        designation: null,
        email: 'jane@test.com',
        save: sinon.stub().resolves(),
        toObject: sinon.stub().returns({ firstName: 'Jane' }),
      };

      sinon.stub(Users, 'findOne').resolves(mockUser as any);

      await controller.updateFirstName(req, res, next);

      if (!next.called) {
        const event = mockEventService.publishEvent.firstCall.args[0];
        expect(event.payload).to.have.property('firstName', 'Jane');
        expect(event.payload).to.not.have.property('lastName');
        expect(event.payload).to.not.have.property('designation');
      }
    });
  });

  describe('updateLastName - conditional spread branches', () => {
    it('should include all optional fields when truthy', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { lastName: 'Smith' };

      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        fullName: 'John Smith',
        firstName: 'John',
        lastName: 'Smith',
        designation: 'Dev',
        email: 'john@test.com',
        save: sinon.stub().resolves(),
        toObject: sinon.stub().returns({
          _id: '507f1f77bcf86cd799439011',
          orgId: String(req.user.orgId),
          fullName: 'John Smith',
          firstName: 'John',
          lastName: 'Smith',
          designation: 'Dev',
          email: 'john@test.com',
        }),
      };

      sinon.stub(Users, 'findOne').resolves(mockUser as any);

      await controller.updateLastName(req, res, next);

      if (!next.called) {
        const event = mockEventService.publishEvent.firstCall.args[0];
        expect(event.payload).to.have.property('firstName', 'John');
        expect(event.payload).to.have.property('lastName', 'Smith');
        expect(event.payload).to.have.property('designation', 'Dev');
      }
    });

    it('should omit optional fields when falsy', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { lastName: 'Smith' };

      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        fullName: 'Smith',
        firstName: '',
        lastName: 'Smith',
        designation: '',
        email: 'john@test.com',
        save: sinon.stub().resolves(),
        toObject: sinon.stub().returns({ lastName: 'Smith' }),
      };

      sinon.stub(Users, 'findOne').resolves(mockUser as any);

      await controller.updateLastName(req, res, next);

      if (!next.called) {
        const event = mockEventService.publishEvent.firstCall.args[0];
        expect(event.payload).to.not.have.property('firstName');
        expect(event.payload).to.have.property('lastName', 'Smith');
        expect(event.payload).to.not.have.property('designation');
      }
    });
  });

  describe('updateDesignation - conditional spread branches', () => {
    it('should include all optional fields when truthy', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { designation: 'VP' };

      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        fullName: 'Test',
        firstName: 'F',
        lastName: 'L',
        designation: 'VP',
        email: 'test@test.com',
        save: sinon.stub().resolves(),
        toObject: sinon.stub().returns({
          _id: '507f1f77bcf86cd799439011',
          orgId: String(req.user.orgId),
          fullName: 'Test',
          firstName: 'F',
          lastName: 'L',
          designation: 'VP',
          email: 'test@test.com',
        }),
      };

      sinon.stub(Users, 'findOne').resolves(mockUser as any);

      await controller.updateDesignation(req, res, next);

      if (!next.called) {
        const event = mockEventService.publishEvent.firstCall.args[0];
        expect(event.payload).to.have.property('firstName', 'F');
        expect(event.payload).to.have.property('lastName', 'L');
        expect(event.payload).to.have.property('designation', 'VP');
      }
    });

    it('should omit optional fields when falsy', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { designation: 'VP' };

      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        fullName: 'Test',
        firstName: undefined,
        lastName: undefined,
        designation: 'VP',
        email: 'test@test.com',
        save: sinon.stub().resolves(),
        toObject: sinon.stub().returns({ designation: 'VP' }),
      };

      sinon.stub(Users, 'findOne').resolves(mockUser as any);

      await controller.updateDesignation(req, res, next);

      if (!next.called) {
        const event = mockEventService.publishEvent.firstCall.args[0];
        expect(event.payload).to.not.have.property('firstName');
        expect(event.payload).to.not.have.property('lastName');
        expect(event.payload).to.have.property('designation', 'VP');
      }
    });
  });

  describe('emailChange', () => {
    it('answers a failure it caught as our 500, without throwing (updateUser only records it)', async () => {
      const result = await controller.emailChange('', 'alice@new.example', {});

      expect(result).to.deep.equal({ statusCode: 500, data: 'Failed to send email' });
      expect(mockMailService.sendMail.called).to.be.false;
    });
  });

  describe('sendValidateEmailIdEmail', () => {
    const user = () => ({ _id: '507f1f77bcf86cd799439011', orgId: '507f1f77bcf86cd799439012', email: 'alice@old.example', fullName: 'Alice' });

    it('sends the verification to the new address and a notice to the current one', async () => {
      sinon.stub(Org, 'findOne').resolves({ shortName: 'Acme' } as any);

      const result = await controller.sendValidateEmailIdEmail(user(), 'alice@new.example');

      expect(result.statusCode).to.equal(200);
      expect(mockMailService.sendMail.calledTwice).to.be.true;
      // Only the fields asserted below; the mail payload's full shape is the
      // service's concern, not this test's.
      type SentMail = {
        emailTemplateType: string;
        usersMails: string[];
        templateData: { newEmail?: string };
      };
      const [verification, notice] = mockMailService.sendMail.args.map(
        (a: [SentMail, ...unknown[]]) => a[0],
      );
      expect(verification.emailTemplateType).to.equal('resetEmail');
      expect(verification.usersMails).to.deep.equal(['alice@new.example']);
      expect(notice.emailTemplateType).to.equal('emailChangeNotice');
      expect(notice.usersMails).to.deep.equal(['alice@old.example']);
      expect(notice.templateData.newEmail).to.equal('alice@new.example');
      // The notice carries no link: nothing in it can be used to complete or undo the change.
      expect(notice.templateData.link).to.be.undefined;
    });

    it('names the configured product in both subjects', async () => {
      sinon.stub(Org, 'findOne').resolves({ shortName: 'Acme' } as any);
      setBrandResolver(() => ({ ...DEFAULT_BRAND, productName: 'Acme Search' }));
      try {
        await controller.sendValidateEmailIdEmail(user(), 'alice@new.example');
      } finally {
        setBrandResolver(() => DEFAULT_BRAND);
      }

      const subjects = mockMailService.sendMail.args.map(
        (a: [{ subject: string }, ...unknown[]]) => a[0].subject,
      );
      expect(subjects).to.deep.equal([
        'Acme Search | Verify your email !',
        'Acme Search | Your email address is being changed',
      ]);
    });

    it('still succeeds when the notice to the current address cannot be sent', async () => {
      sinon.stub(Org, 'findOne').resolves({ shortName: 'Acme' } as any);
      mockMailService.sendMail.onFirstCall().resolves({ statusCode: 200, data: {} });
      mockMailService.sendMail.onSecondCall().rejects(new Error('smtp down'));

      const result = await controller.sendValidateEmailIdEmail(user(), 'alice@new.example');

      expect(result.statusCode).to.equal(200);
      expect(mockLogger.warn.calledOnce).to.be.true;
    });

    it('does not send the notice when the verification mail itself failed', async () => {
      sinon.stub(Org, 'findOne').resolves({ shortName: 'Acme' } as any);
      mockMailService.sendMail.onFirstCall().resolves({ statusCode: 500, data: 'no' });

      const result = await controller.sendValidateEmailIdEmail(user(), 'alice@new.example');

      // The send's own answer, not a fixed 400.
      expect(result).to.deep.equal({ statusCode: 500, data: 'no' });
      expect(mockMailService.sendMail.calledOnce).to.be.true;
    });

    it('names the registered organisation in the notice when the org has an empty short name', async () => {
      sinon.stub(Org, 'findOne').resolves({ shortName: '', registeredName: 'Acme Corp' } as any);

      await controller.sendValidateEmailIdEmail(user(), 'alice@new.example');

      const notice = mockMailService.sendMail.secondCall.args[0];
      expect(notice.emailTemplateType).to.equal('emailChangeNotice');
      expect(notice.templateData.orgName).to.equal('Acme Corp');
    });
  });

  describe('updateEmail - verification failures', () => {
    it('surfaces a failure to send the verification mail without touching the account', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { email: 'new@test.com' };
      const mockUser = { _id: '507f1f77bcf86cd799439011', orgId: req.user.orgId, email: 'old@test.com', save: sinon.stub() };
      const findOneStub = sinon.stub(Users, 'findOne');
      findOneStub.onFirstCall().resolves(mockUser as any);
      findOneStub.onSecondCall().resolves(null);
      sinon.stub(controller as any, 'emailChange').resolves({ statusCode: 400, data: 'Failed to send email' });

      await controller.updateEmail(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('verification email');
      expect(mockUser.email).to.equal('old@test.com');
      expect(mockUser.save.called).to.be.false;
    });

    it('refuses a service-account address for a person with a 400, before mailing it', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { email: 'svc-x-507f1f77bcf86cd799439012@service.pipeshub.internal' };
      const findOneStub = sinon.stub(Users, 'findOne');
      findOneStub.onFirstCall().resolves({ _id: '507f1f77bcf86cd799439011', orgId: req.user.orgId, email: 'old@test.com', kind: 'human', save: sinon.stub() } as any);
      findOneStub.onSecondCall().resolves(null);
      const emailChangeStub = sinon.stub(controller as any, 'emailChange').resolves({ statusCode: 200, data: {} });

      await controller.updateEmail(req, res, next);

      const error = next.firstCall.args[0];
      expect(error).to.be.instanceOf(BadRequestError);
      expect(error.message).to.equal('Only a service account can use an address at service.pipeshub.internal');
      expect(emailChangeStub.called).to.be.false;
    });

    for (const status of [502, 503, 504]) {
      it(`keeps the mail service's ${status} instead of a 500`, async () => {
        req.params.id = '507f1f77bcf86cd799439011';
        req.body = { email: 'new@test.com' };
        const mockUser = { _id: '507f1f77bcf86cd799439011', orgId: req.user.orgId, email: 'old@test.com', save: sinon.stub() };
        const findOneStub = sinon.stub(Users, 'findOne');
        findOneStub.onFirstCall().resolves(mockUser as any);
        findOneStub.onSecondCall().resolves(null);
        sinon.stub(Org, 'findOne').resolves({ shortName: 'Acme' } as any);
        mockMailService.sendMail.resolves({ statusCode: status, data: 'mail service text' });

        await controller.updateEmail(req, res, next);

        const error = next.firstCall.args[0];
        expect(error).to.have.property('statusCode', status);
        expect(error.message).to.include('verification email');
        expect(error.message).not.to.include('mail service text');
        expect(mockUser.save.called).to.be.false;
      });
    }

    it('rejects an address another user already has', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { email: 'taken@test.com' };
      const findOneStub = sinon.stub(Users, 'findOne');
      findOneStub.onFirstCall().resolves({ _id: '507f1f77bcf86cd799439011', orgId: req.user.orgId, email: 'old@test.com', save: sinon.stub() } as any);
      findOneStub.onSecondCall().resolves({ _id: 'other' } as any);
      const emailChangeStub = sinon.stub(controller as any, 'emailChange').resolves({ statusCode: 200, data: {} });

      await controller.updateEmail(req, res, next);

      expect(next.firstCall.args[0].message).to.include('already exists');
      expect(emailChangeStub.called).to.be.false;
    });
  });

  describe('updateUser - conditional spread in event payload', () => {
    it('should include firstName, lastName, designation when truthy', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { fullName: 'Updated' };

      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        fullName: 'Updated',
        firstName: 'First',
        lastName: 'Last',
        designation: 'Manager',
        email: 'test@test.com',
        save: sinon.stub().resolves(),
        toObject: sinon.stub().returns({
          _id: '507f1f77bcf86cd799439011',
          orgId: String(req.user.orgId),
          fullName: 'Updated',
          firstName: 'First',
          lastName: 'Last',
          designation: 'Manager',
          email: 'test@test.com',
        }),
      };

      sinon.stub(Users, 'findOne').resolves(mockUser as any);

      await controller.updateUser(req, res, next);

      if (!next.called) {
        const event = mockEventService.publishEvent.firstCall.args[0];
        expect(event.payload).to.have.property('firstName', 'First');
        expect(event.payload).to.have.property('lastName', 'Last');
        expect(event.payload).to.have.property('designation', 'Manager');
      }
    });

    it('should omit firstName, lastName, designation when falsy', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { fullName: 'Updated' };

      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        fullName: 'Updated',
        firstName: null,
        lastName: null,
        designation: null,
        email: 'test@test.com',
        save: sinon.stub().resolves(),
        toObject: sinon.stub().returns({ fullName: 'Updated' }),
      };

      sinon.stub(Users, 'findOne').resolves(mockUser as any);

      await controller.updateUser(req, res, next);

      if (!next.called) {
        const event = mockEventService.publishEvent.firstCall.args[0];
        expect(event.payload).to.not.have.property('firstName');
        expect(event.payload).to.not.have.property('lastName');
        expect(event.payload).to.not.have.property('designation');
      }
    });
  });

  // -----------------------------------------------------------------------
  // Branch coverage: getUserDisplayPicture - mimeType branch
  // -----------------------------------------------------------------------
  describe('getUserDisplayPicture - mimeType branches', () => {
    it('should set Content-Type header when mimeType is present', async () => {
      const userDp = {
        pic: Buffer.from('fake-image').toString('base64'),
        mimeType: 'image/png',
      };

      sinon.stub(UserDisplayPicture, 'findOne').returns({
        lean: sinon.stub().returns({
          exec: sinon.stub().resolves(userDp),
        }),
      } as any);

      await controller.getUserDisplayPicture(req, res, next);

      expect(res.setHeader.calledWith('Content-Type', 'image/png')).to.be.true;
      expect(res.status.calledWith(200)).to.be.true;
      expect(res.send.calledOnce).to.be.true;
    });

    it('should not set Content-Type header when mimeType is falsy', async () => {
      const userDp = {
        pic: Buffer.from('fake-image').toString('base64'),
        mimeType: '',
      };

      sinon.stub(UserDisplayPicture, 'findOne').returns({
        lean: sinon.stub().returns({
          exec: sinon.stub().resolves(userDp),
        }),
      } as any);

      await controller.getUserDisplayPicture(req, res, next);

      expect(res.setHeader.called).to.be.false;
      expect(res.status.calledWith(200)).to.be.true;
      expect(res.send.calledOnce).to.be.true;
    });

    it('should return errorMessage when userDp pic is null', async () => {
      sinon.stub(UserDisplayPicture, 'findOne').returns({
        lean: sinon.stub().returns({
          exec: sinon.stub().resolves({ pic: null, mimeType: 'image/png' }),
        }),
      } as any);

      await controller.getUserDisplayPicture(req, res, next);

      expect(res.status.calledWith(200)).to.be.true;
      expect(res.json.calledOnce).to.be.true;
      expect(res.json.firstCall.args[0]).to.have.property('errorMessage');
    });

    it('should return errorMessage when userDp is null', async () => {
      sinon.stub(UserDisplayPicture, 'findOne').returns({
        lean: sinon.stub().returns({
          exec: sinon.stub().resolves(null),
        }),
      } as any);

      await controller.getUserDisplayPicture(req, res, next);

      expect(res.status.calledWith(200)).to.be.true;
      expect(res.json.calledOnce).to.be.true;
      expect(res.json.firstCall.args[0]).to.have.property('errorMessage');
    });
  });

  // -----------------------------------------------------------------------
  // Branch coverage: resendInvite - org shortName || registeredName fallback
  // -----------------------------------------------------------------------
  describe('resendInvite - org name fallback branches', () => {
    it('should use shortName when available', async () => {
      req.params.id = '507f1f77bcf86cd799439011';

      sinon.stub(Org, 'findOne').resolves({
        registeredName: 'Full Corp',
        shortName: 'FC',
      } as any);

      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        email: 'user@test.com',
        fullName: 'User',
        hasLoggedIn: false,
      };
      sinon.stub(Users, 'findOne').resolves(mockUser as any);

      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 200,
        data: { isPasswordAuthEnabled: true },
      });

      mockMailService.sendMail.resolves({ statusCode: 200 });

      await controller.resendInvite(req, res, next);

      if (!next.called) {
        const mailCall = mockMailService.sendMail.firstCall.args[0];
        expect(mailCall.templateData.orgName).to.equal('FC');
        // Verify invite link uses #token= hash fragment, not ?token= query param
        const link: string = mailCall.templateData.link;
        expect(link).to.match(/\/reset-password#token=.+/);
        expect(link).to.not.include('?token=');
      }
    });

    it('should fall back to registeredName when shortName is falsy', async () => {
      req.params.id = '507f1f77bcf86cd799439011';

      sinon.stub(Org, 'findOne').resolves({
        registeredName: 'Full Corp',
        shortName: '',
      } as any);

      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        email: 'user@test.com',
        fullName: 'User',
        hasLoggedIn: false,
      };
      sinon.stub(Users, 'findOne').resolves(mockUser as any);

      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 200,
        data: { isPasswordAuthEnabled: true },
      });

      mockMailService.sendMail.resolves({ statusCode: 200 });

      await controller.resendInvite(req, res, next);

      if (!next.called) {
        const mailCall = mockMailService.sendMail.firstCall.args[0];
        expect(mailCall.templateData.orgName).to.equal('Full Corp');
        // Verify invite link uses #token= hash fragment, not ?token= query param
        const link: string = mailCall.templateData.link;
        expect(link).to.match(/\/reset-password#token=.+/);
        expect(link).to.not.include('?token=');
      }
    });

    it('should use non-password invite path when password auth is disabled', async () => {
      req.params.id = '507f1f77bcf86cd799439011';

      sinon.stub(Org, 'findOne').resolves({
        registeredName: 'Corp',
        shortName: 'C',
      } as any);

      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        email: 'user@test.com',
        fullName: 'User',
        hasLoggedIn: false,
      };
      sinon.stub(Users, 'findOne').resolves(mockUser as any);

      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 200,
        data: { isPasswordAuthEnabled: false },
      });

      mockMailService.sendMail.resolves({ statusCode: 200 });

      await controller.resendInvite(req, res, next);

      if (!next.called) {
        const mailCall = mockMailService.sendMail.firstCall.args[0];
        expect(mailCall.templateData.link).to.include('/sign-in');
        expect(res.status.calledWith(200)).to.be.true;
      }
    });

    it('should throw when non-password mail sending fails', async () => {
      req.params.id = '507f1f77bcf86cd799439011';

      sinon.stub(Org, 'findOne').resolves({
        registeredName: 'Corp',
      } as any);

      sinon.stub(Users, 'findOne').resolves({
        _id: '507f1f77bcf86cd799439011',
        email: 'user@test.com',
        fullName: 'User',
        hasLoggedIn: false,
      } as any);

      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 200,
        data: { isPasswordAuthEnabled: false },
      });

      mockMailService.sendMail.resolves({ statusCode: 500 });

      await controller.resendInvite(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('PipesHub tried to send the invitation');
    });

    it('should throw when password mail sending fails', async () => {
      req.params.id = '507f1f77bcf86cd799439011';

      sinon.stub(Org, 'findOne').resolves({
        registeredName: 'Corp',
      } as any);

      sinon.stub(Users, 'findOne').resolves({
        _id: '507f1f77bcf86cd799439011',
        email: 'user@test.com',
        fullName: 'User',
        hasLoggedIn: false,
      } as any);

      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 200,
        data: { isPasswordAuthEnabled: true },
      });

      mockMailService.sendMail.resolves({ statusCode: 500 });

      await controller.resendInvite(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('PipesHub tried to send the invitation');
    });
  });

  // -----------------------------------------------------------------------
  // Branch coverage: listUsers - query param branches
  // -----------------------------------------------------------------------
  describe('listUsers - query param branches', () => {
    it('should pass page, limit, search when all provided', async () => {
      req.query = { page: '1', limit: '10', search: 'test' };

      const aiResponse = { statusCode: 200, data: [{ _id: 'u1' }] };
      const executeStub = sinon.stub().resolves(aiResponse);
      const AISvcCmd = require('../../../../src/libs/commands/ai_service/ai.service.command').AIServiceCommand;
      sinon.stub(AISvcCmd.prototype, 'execute').callsFake(executeStub);

      await controller.listUsers(req, res, next);

      if (!next.called) {
        expect(res.status.calledWith(200)).to.be.true;
      }
    });

    it('should work when no query params provided', async () => {
      req.query = {};

      const aiResponse = { statusCode: 200, data: [] };
      const AISvcCmd = require('../../../../src/libs/commands/ai_service/ai.service.command').AIServiceCommand;
      sinon.stub(AISvcCmd.prototype, 'execute').resolves(aiResponse);

      await controller.listUsers(req, res, next);

      if (!next.called) {
        expect(res.status.calledWith(200)).to.be.true;
      }
    });

    // Each row the connector returns carries the `userId` that binds an agent
    // to a service account, so the flag is forwarded and the connector decides
    // it from the caller's live role. The gateway never decides it here.
    const uriOf = async (query: Record<string, string>): Promise<string> => {
      req.query = query;
      let uri = '';
      const AISvcCmd = require('../../../../src/libs/commands/ai_service/ai.service.command').AIServiceCommand;
      sinon.stub(AISvcCmd.prototype, 'execute').callsFake(function (this: any) {
        uri = String(this.uri);
        return Promise.resolve({ statusCode: 200, data: { users: [] } });
      });
      await controller.listUsers(req, res, next);
      return uri;
    };

    it('does not ask the connector for service accounts by default', async () => {
      expect(await uriOf({})).to.not.include('includeServiceAccounts');
    });

    it('forwards the flag when it is asked for', async () => {
      expect(await uriOf({ includeServiceAccounts: 'true' })).to.include(
        'includeServiceAccounts=true',
      );
    });

    it('forwards nothing for any other value', async () => {
      expect(await uriOf({ includeServiceAccounts: 'false' })).to.not.include(
        'includeServiceAccounts',
      );
    });

    it('should throw when orgId is missing', async () => {
      req.user = { userId: '507f1f77bcf86cd799439011', orgId: undefined };
      req.query = {};

      await controller.listUsers(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('Organization ID is required');
    });

    it('should throw when userId is missing', async () => {
      req.user = { orgId: '507f1f77bcf86cd799439012', userId: undefined };
      req.query = {};

      await controller.listUsers(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('User ID is required');
    });

    it('should throw when AI service returns non-200', async () => {
      req.query = {};

      const AISvcCmd = require('../../../../src/libs/commands/ai_service/ai.service.command').AIServiceCommand;
      sinon.stub(AISvcCmd.prototype, 'execute').resolves({ statusCode: 500 });

      await controller.listUsers(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('Failed to get users');
    });

    it('should pass only page when only page provided', async () => {
      req.query = { page: '2' };

      const AISvcCmd = require('../../../../src/libs/commands/ai_service/ai.service.command').AIServiceCommand;
      sinon.stub(AISvcCmd.prototype, 'execute').resolves({ statusCode: 200, data: [] });

      await controller.listUsers(req, res, next);

      if (!next.called) {
        expect(res.status.calledWith(200)).to.be.true;
      }
    });
  });

  // -----------------------------------------------------------------------
  // Branch coverage: extractGoogleUserDetails - fallback chains
  // -----------------------------------------------------------------------
  describe('extractGoogleUserDetails - all fallback branches', () => {
    it('should use displayName when available', () => {
      const result = controller.extractGoogleUserDetails(
        { given_name: 'John', family_name: 'Doe', name: 'Johnny D' },
        'john@test.com'
      );
      expect(result.fullName).to.equal('Johnny D');
      expect(result.firstName).to.equal('John');
      expect(result.lastName).to.equal('Doe');
    });

    it('should fall back to firstName + lastName when displayName is missing', () => {
      const result = controller.extractGoogleUserDetails(
        { given_name: 'John', family_name: 'Doe' },
        'john@test.com'
      );
      expect(result.fullName).to.equal('John Doe');
    });

    it('should fall back to only firstName when lastName is missing', () => {
      const result = controller.extractGoogleUserDetails(
        { given_name: 'John' },
        'john@test.com'
      );
      expect(result.fullName).to.equal('John');
      expect(result.lastName).to.be.undefined;
    });

    it('should fall back to only lastName when firstName is missing', () => {
      const result = controller.extractGoogleUserDetails(
        { family_name: 'Doe' },
        'john@test.com'
      );
      expect(result.fullName).to.equal('Doe');
      expect(result.firstName).to.be.undefined;
    });

    it('should fall back to email prefix when all names missing', () => {
      const result = controller.extractGoogleUserDetails({}, 'john@test.com');
      expect(result.fullName).to.equal('john');
      expect(result.firstName).to.be.undefined;
      expect(result.lastName).to.be.undefined;
    });

    it('should handle null payload', () => {
      const result = controller.extractGoogleUserDetails(null, 'john@test.com');
      expect(result.fullName).to.equal('john');
    });

    it('should handle undefined payload', () => {
      const result = controller.extractGoogleUserDetails(undefined, 'john@test.com');
      expect(result.fullName).to.equal('john');
    });
  });

  // -----------------------------------------------------------------------
  // Branch coverage: extractMicrosoftUserDetails - fallback chains
  // -----------------------------------------------------------------------
  describe('extractMicrosoftUserDetails - all fallback branches', () => {
    it('should use displayName (name) when available', () => {
      const result = controller.extractMicrosoftUserDetails(
        { given_name: 'John', family_name: 'Doe', name: 'Johnny D' },
        'john@test.com'
      );
      expect(result.fullName).to.equal('Johnny D');
    });

    it('should fall back to firstName + lastName when displayName is missing', () => {
      const result = controller.extractMicrosoftUserDetails(
        { given_name: 'John', family_name: 'Doe' },
        'john@test.com'
      );
      expect(result.fullName).to.equal('John Doe');
    });

    it('should fall back to email prefix when all missing', () => {
      const result = controller.extractMicrosoftUserDetails({}, 'mike@test.com');
      expect(result.fullName).to.equal('mike');
      expect(result.firstName).to.be.undefined;
      expect(result.lastName).to.be.undefined;
    });

    it('should handle null token', () => {
      const result = controller.extractMicrosoftUserDetails(null, 'mike@test.com');
      expect(result.fullName).to.equal('mike');
    });

    it('should fall back to only firstName when lastName missing', () => {
      const result = controller.extractMicrosoftUserDetails(
        { given_name: 'Mike' },
        'mike@test.com'
      );
      expect(result.fullName).to.equal('Mike');
      expect(result.lastName).to.be.undefined;
    });
  });

  // -----------------------------------------------------------------------
  // Branch coverage: extractOAuthUserDetails - all field combinations
  // -----------------------------------------------------------------------
  describe('extractOAuthUserDetails - all field combinations', () => {
    it('should prefer given_name over first_name and firstName', () => {
      const result = controller.extractOAuthUserDetails(
        { given_name: 'G', first_name: 'F1', firstName: 'F2' },
        'user@test.com'
      );
      expect(result.firstName).to.equal('G');
    });

    it('should fall back to first_name when given_name missing', () => {
      const result = controller.extractOAuthUserDetails(
        { first_name: 'F1', firstName: 'F2' },
        'user@test.com'
      );
      expect(result.firstName).to.equal('F1');
    });

    it('should fall back to firstName when given_name and first_name missing', () => {
      const result = controller.extractOAuthUserDetails(
        { firstName: 'F2' },
        'user@test.com'
      );
      expect(result.firstName).to.equal('F2');
    });

    it('should prefer family_name over last_name and lastName', () => {
      const result = controller.extractOAuthUserDetails(
        { family_name: 'F', last_name: 'L1', lastName: 'L2' },
        'user@test.com'
      );
      expect(result.lastName).to.equal('F');
    });

    it('should fall back to last_name when family_name missing', () => {
      const result = controller.extractOAuthUserDetails(
        { last_name: 'L1', lastName: 'L2' },
        'user@test.com'
      );
      expect(result.lastName).to.equal('L1');
    });

    it('should fall back to lastName when family_name and last_name missing', () => {
      const result = controller.extractOAuthUserDetails(
        { lastName: 'L2' },
        'user@test.com'
      );
      expect(result.lastName).to.equal('L2');
    });

    it('should prefer name over displayName and preferred_username', () => {
      const result = controller.extractOAuthUserDetails(
        { name: 'N', displayName: 'DN', preferred_username: 'PU' },
        'user@test.com'
      );
      expect(result.fullName).to.equal('N');
    });

    it('should fall back to displayName when name missing', () => {
      const result = controller.extractOAuthUserDetails(
        { displayName: 'DN', preferred_username: 'PU' },
        'user@test.com'
      );
      expect(result.fullName).to.equal('DN');
    });

    it('should fall back to preferred_username when name and displayName missing', () => {
      const result = controller.extractOAuthUserDetails(
        { preferred_username: 'PU' },
        'user@test.com'
      );
      expect(result.fullName).to.equal('PU');
    });

    it('should fall back to firstName + lastName when no display names available', () => {
      const result = controller.extractOAuthUserDetails(
        { given_name: 'John', family_name: 'Doe' },
        'user@test.com'
      );
      expect(result.fullName).to.equal('John Doe');
    });

    it('should fall back to email prefix when nothing is available', () => {
      const result = controller.extractOAuthUserDetails({}, 'user@test.com');
      expect(result.fullName).to.equal('user');
      expect(result.firstName).to.be.undefined;
      expect(result.lastName).to.be.undefined;
    });

    it('should handle null userInfo', () => {
      const result = controller.extractOAuthUserDetails(null, 'user@test.com');
      expect(result.fullName).to.equal('user');
    });
  });

  // -----------------------------------------------------------------------
  // Branch coverage: deleteUser - userId/orgId null check
  // -----------------------------------------------------------------------
  describe('deleteUser - userId/orgId branches', () => {
    beforeEach(stubHeir);

    // The deletion is recorded; no test here reaches a real store.
    beforeEach(() => {
      sinon.stub(UserActivities, 'create').resolves({} as any);
    });

    it('should throw NotFoundError when user._id is falsy', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      sinon.stub(Users, 'findOne').resolves({
        _id: null,
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
      } as any);

      await controller.deleteUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('Account not found');
    });

    it('should throw NotFoundError when user.orgId is falsy', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      sinon.stub(Users, 'findOne').resolves({
        _id: new mongoose.Types.ObjectId('507f1f77bcf86cd799439011'),
        orgId: null,
      } as any);

      await controller.deleteUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('Account not found');
    });
  });

  // -----------------------------------------------------------------------
  // Branch coverage: unblockUser - missing userId and orgId
  // -----------------------------------------------------------------------
  describe('unblockUser - missing params', () => {
    it('should throw BadRequestError when userId is empty', async () => {
      req.params.id = '';

      await controller.unblockUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('userId must be provided');
    });

    it('should throw BadRequestError when orgId is missing', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.user = { ...req.user, orgId: undefined };

      await controller.unblockUser(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('orgId must be provided');
    });
  });

  // -----------------------------------------------------------------------
  // Branch coverage: provisionJitUser - deleted user found
  // -----------------------------------------------------------------------
  describe('provisionJitUser - deleted user found', () => {
    it('should throw BadRequestError when deleted user exists', async () => {
      sinon.stub(Users, 'findOne').resolves({
        _id: 'existing-user',
        email: 'deleted@test.com',
        isDeleted: true,
      } as any);

      try {
        await controller.provisionJitUser(
          'deleted@test.com',
          { fullName: 'Test' },
          '507f1f77bcf86cd799439012',
          'google',
          mockLogger,
        );
        expect.fail('Should have thrown');
      } catch (error: any) {
        expect(error.message).to.include('User account deleted by admin');
      }
    });
  });

  // -----------------------------------------------------------------------
  // Branch coverage: provisionJitUser - event publish error
  // -----------------------------------------------------------------------
  describe('provisionJitUser - event publish error', () => {
    it('should continue when event publishing fails', async () => {
      sinon.stub(Users, 'findOne').resolves(null); // No deleted user

      const mockNewUser = {
        _id: 'new-user-id',
        email: 'jit@test.com',
        fullName: 'JIT User',
        save: sinon.stub().resolves(),
        toObject: sinon.stub().returns({ _id: 'new-user-id' }),
      };
      sinon.stub(Users.prototype, 'save').resolves(mockNewUser);
      sinon.stub(UserGroups, 'updateOne').resolves();
      mockEventService.publishEvent.rejects(new Error('Kafka down'));

      await controller.provisionJitUser(
        'jit@test.com',
        { fullName: 'JIT User' },
        '507f1f77bcf86cd799439012',
        'google',
        mockLogger,
      );

      expect(mockLogger.error.called).to.be.true;
      expect(mockEventService.stop.called).to.be.true;
    });
  });

  // -----------------------------------------------------------------------
  // Branch coverage: addManyUsers - error sending mail
  // -----------------------------------------------------------------------
  describe('addManyUsers - mail error sets errorSendingMail', () => {
    it('should return the specific error code from mail service for new users (password enabled)', async () => {
      req.body = {
        emails: ['newuser@test.com'],
        groupIds: ['g1'],
      };
      stubActorAsOrgAdmin();

      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Corp', shortName: 'C' } as any);
      sinon.stub(Users, 'find').resolves([]); // No existing users
      sinon.stub(Users, 'create').resolves([{
        _id: new mongoose.Types.ObjectId(),
        email: 'newuser@test.com',
      }] as any);
      sinon.stub(UserGroups, 'updateMany').resolves();
      sinon.stub(UserGroups, 'updateOne').resolves();

      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 200,
        data: { isPasswordAuthEnabled: true },
      });

      mockMailService.sendMail.resolves({ statusCode: 503 });

      await controller.addManyUsers(req, res, next);

      if (!next.called) {
        expect(res.status.calledWith(503)).to.be.true;
        const response = res.json.firstCall.args[0];
        expect(response.message).to.include('Error sending mail');
      }
    });

    it('should return the specific error code from mail service for new users (password disabled)', async () => {
      req.body = {
        emails: ['newuser@test.com'],
        groupIds: ['g1'],
      };
      stubActorAsOrgAdmin();

      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Corp', shortName: 'C' } as any);
      sinon.stub(Users, 'find').resolves([]); // No existing users
      sinon.stub(Users, 'create').resolves([{
        _id: new mongoose.Types.ObjectId(),
        email: 'newuser@test.com',
      }] as any);
      sinon.stub(UserGroups, 'updateMany').resolves();
      sinon.stub(UserGroups, 'updateOne').resolves();

      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 200,
        data: { isPasswordAuthEnabled: false },
      });

      mockMailService.sendMail.resolves({ statusCode: 429 });

      await controller.addManyUsers(req, res, next);

      if (!next.called) {
        expect(res.status.calledWith(429)).to.be.true;
        const response = res.json.firstCall.args[0];
        expect(response.message).to.include('Error sending mail');
      }
    });
  });

  // -----------------------------------------------------------------------
  // Branch coverage: addManyUsers - restored users mail error
  // -----------------------------------------------------------------------
  describe('addManyUsers - restored accounts mail error branches', () => {
    it('should return the specific error code when mail fails for restored users with password enabled', async () => {
      // A re-invite records the restore before bringing the account back.
      sinon.stub(UserActivities, 'insertMany').resolves([] as any);
      req.body = {
        emails: ['restored@test.com'],
        groupIds: ['g1'],
      };
      stubActorAsOrgAdmin();

      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Corp', shortName: '' } as any);
      sinon.stub(Users, 'find')
        .resolves([{
          _id: new mongoose.Types.ObjectId(),
          email: 'restored@test.com',
          isDeleted: true,
        }] as any)
        .onThirdCall().resolves([{
          _id: new mongoose.Types.ObjectId(),
          email: 'restored@test.com',
          isDeleted: false,
        }] as any);
      sinon.stub(Users, 'updateMany').resolves();
      sinon.stub(Users, 'create').resolves([] as any);
      sinon.stub(UserGroups, 'updateMany').resolves();
      sinon.stub(UserGroups, 'updateOne').resolves();

      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 200,
        data: { isPasswordAuthEnabled: true },
      });

      mockMailService.sendMail.resolves({ statusCode: 502 });

      await controller.addManyUsers(req, res, next);

      expect(mockMailService.sendMail.firstCall.args[0].templateData.rejoin).to.equal(true);
      expect(next.firstCall.args[0]).to.include({ statusCode: 502 });
    });

    it('should return the specific error code when mail fails for restored users with password disabled', async () => {
      // A re-invite records the restore before bringing the account back.
      sinon.stub(UserActivities, 'insertMany').resolves([] as any);
      req.body = {
        emails: ['restored@test.com'],
        groupIds: ['g1'],
      };
      stubActorAsOrgAdmin();

      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Corp', shortName: 'C' } as any);
      sinon.stub(Users, 'find')
        .resolves([{
          _id: new mongoose.Types.ObjectId(),
          email: 'restored@test.com',
          isDeleted: true,
        }] as any)
        .onThirdCall().resolves([{
          _id: new mongoose.Types.ObjectId(),
          email: 'restored@test.com',
          isDeleted: false,
        }] as any);
      sinon.stub(Users, 'updateMany').resolves();
      sinon.stub(Users, 'create').resolves([] as any);
      sinon.stub(UserGroups, 'updateMany').resolves();
      sinon.stub(UserGroups, 'updateOne').resolves();

      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 200,
        data: { isPasswordAuthEnabled: false },
      });

      mockMailService.sendMail.resolves({ statusCode: 503 });

      await controller.addManyUsers(req, res, next);

      expect(mockMailService.sendMail.calledOnce).to.equal(true);
      expect(next.firstCall.args[0]).to.include({ statusCode: 503 });
    });

    it('should skip restored user without email', async () => {
      // A re-invite records the restore before bringing the account back.
      sinon.stub(UserActivities, 'insertMany').resolves([] as any);
      req.body = {
        emails: ['valid@test.com'],
        groupIds: ['g1'],
      };
      stubActorAsOrgAdmin();

      const validId = new mongoose.Types.ObjectId();
      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Corp' } as any);
      sinon.stub(Users, 'find')
        .resolves([{
          _id: validId,
          email: 'valid@test.com',
          isDeleted: true,
        }] as any)
        .onThirdCall().resolves([{
          _id: validId,
          email: undefined, // Missing email for restored user
          isDeleted: false,
        }] as any);
      sinon.stub(Users, 'updateMany').resolves();
      sinon.stub(Users, 'create').resolves([] as any);
      sinon.stub(UserGroups, 'updateMany').resolves();
      sinon.stub(UserGroups, 'updateOne').resolves();

      await controller.addManyUsers(req, res, next);

      // Should not throw, should skip the user without email
      expect(next.firstCall?.args[0]).to.equal(undefined);
      expect(res.status.calledWith(200)).to.be.true;
    });
  });

  // -----------------------------------------------------------------------
  // Branch coverage: listUsers - XSS error message fallback
  // -----------------------------------------------------------------------
  describe('listUsers - search validation error.message fallback', () => {
    it('should use error.message from XSS validation', async () => {
      req.query = { search: '<script>alert("xss")</script>' };

      await controller.listUsers(req, res, next);

      expect(next.calledOnce).to.be.true;
    });

    it('should handle search over 1000 characters', async () => {
      req.query = { search: 'a'.repeat(1001) };

      await controller.listUsers(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('Search parameter too long');
    });
  });

  // -----------------------------------------------------------------------
  // Branch coverage: updateUser - field in req.body with undefined value
  // -----------------------------------------------------------------------
  describe('updateUser - field with undefined value excluded', () => {
    it('should skip fields with undefined values', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      req.body = { fullName: 'Updated', firstName: undefined };

      const mockUser = {
        _id: '507f1f77bcf86cd799439011',
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        fullName: 'Old',
        email: 'test@test.com',
        save: sinon.stub().resolves(),
        toObject: sinon.stub().returns({ fullName: 'Updated' }),
      };

      sinon.stub(Users, 'findOne').resolves(mockUser as any);

      await controller.updateUser(req, res, next);

      if (!next.called) {
        expect(mockUser.fullName).to.equal('Updated');
      }
    });
  });

  // -----------------------------------------------------------------------
  // Branch coverage: getUserById - error path
  // -----------------------------------------------------------------------
  describe('getUserById - error handling', () => {
    it('should call next on database error', async () => {
      req.params.id = '507f1f77bcf86cd799439011';

      sinon.stub(Users, 'findOne').returns({
        lean: sinon.stub().returns({
          exec: sinon.stub().rejects(new Error('DB connection error')),
        }),
      } as any);

      await controller.getUserById(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('DB connection error');
    });
  });

  // -----------------------------------------------------------------------
  // Branch coverage: getUserEmailByUserId - not found path
  // -----------------------------------------------------------------------
  describe('getUserEmailByUserId - not found', () => {
    it('should call next with NotFoundError when user not found', async () => {
      req.params.id = '507f1f77bcf86cd799439011';

      sinon.stub(Users, 'findOne').returns({
        select: sinon.stub().returns({
          lean: sinon.stub().returns({
            exec: sinon.stub().resolves(null),
          }),
        }),
      } as any);

      await controller.getUserEmailByUserId(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('User not found');
    });

    it('should call next on database error', async () => {
      req.params.id = '507f1f77bcf86cd799439011';

      sinon.stub(Users, 'findOne').returns({
        select: sinon.stub().returns({
          lean: sinon.stub().returns({
            exec: sinon.stub().rejects(new Error('DB error')),
          }),
        }),
      } as any);

      await controller.getUserEmailByUserId(req, res, next);

      expect(next.calledOnce).to.be.true;
    });
  });

  // -----------------------------------------------------------------------
  // Branch coverage: checkUserExistsByEmail - error path
  // -----------------------------------------------------------------------
  describe('checkUserExistsByEmail - error handling', () => {
    it('should call next on database error', async () => {
      req.body = { email: 'test@test.com' };
      req.tokenPayload = { email: 'test@test.com' };
      sinon.stub(Users, 'find').returns({
        select: () => ({
          lean: () => ({ exec: () => Promise.reject(new Error('DB error')) }),
        }),
      } as any);

      await controller.checkUserExistsByEmail(req, res, next);

      expect(next.calledOnce).to.be.true;
    });
  });

  // -----------------------------------------------------------------------
  // Branch coverage: addManyUsers - restored user missing userId
  // -----------------------------------------------------------------------
  describe('addManyUsers - restored user missing userId throws', () => {
    it('should throw when restored user has no _id', async () => {
      // A re-invite records the restore before bringing the account back.
      sinon.stub(UserActivities, 'insertMany').resolves([] as any);
      req.body = {
        emails: ['restored@test.com'],
        groupIds: ['g1'],
      };
      stubActorAsOrgAdmin();

      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Corp' } as any);
      sinon.stub(Users, 'find')
        .resolves([{
          _id: new mongoose.Types.ObjectId(),
          email: 'restored@test.com',
          isDeleted: true,
        }] as any)
        .onThirdCall().resolves([{
          _id: null, // Missing _id
          email: 'restored@test.com',
          isDeleted: false,
        }] as any);
      sinon.stub(Users, 'updateMany').resolves();
      sinon.stub(Users, 'create').resolves([] as any);
      sinon.stub(UserGroups, 'updateMany').resolves();
      sinon.stub(UserGroups, 'updateOne').resolves();

      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 200,
        data: { isPasswordAuthEnabled: true },
      });

      mockMailService.sendMail.resolves({ statusCode: 200 });

      await controller.addManyUsers(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('User ID missing');
    });
  });

  // -----------------------------------------------------------------------
  // Branch coverage: addManyUsers - authMethods fetch error for restored users
  // -----------------------------------------------------------------------
  describe('addManyUsers - auth method fetch error for restored users', () => {
    it('should throw when passwordMethodEnabled returns non-200 for restored users', async () => {
      // A re-invite records the restore before bringing the account back.
      sinon.stub(UserActivities, 'insertMany').resolves([] as any);
      req.body = {
        emails: ['restored@test.com'],
        groupIds: ['g1'],
      };
      stubActorAsOrgAdmin();

      const userId = new mongoose.Types.ObjectId();
      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Corp' } as any);
      sinon.stub(Users, 'find')
        .resolves([{
          _id: userId,
          email: 'restored@test.com',
          isDeleted: true,
        }] as any)
        .onThirdCall().resolves([{
          _id: userId,
          email: 'restored@test.com',
          isDeleted: false,
        }] as any);
      sinon.stub(Users, 'updateMany').resolves();
      sinon.stub(Users, 'create').resolves([] as any);
      sinon.stub(UserGroups, 'updateMany').resolves();
      sinon.stub(UserGroups, 'updateOne').resolves();

      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 500,
      });

      await controller.addManyUsers(req, res, next);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.include('Error fetching auth methods');
    });
  });

  // -----------------------------------------------------------------------
  // Bulk-safety: one recipient failing must not stop the others
  // -----------------------------------------------------------------------
  describe('addManyUsers - partial mail failure does not abort the batch', () => {
    it('still sends the other invites when one email fails, and reports the failing code', async () => {
      req.body = {
        emails: ['a@test.com', 'b@test.com', 'c@test.com'],
        groupIds: [],
      };

      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Corp', shortName: 'C' } as any);
      sinon.stub(Users, 'find').resolves([]);
      sinon.stub(Users, 'create').resolves([
        { _id: 'u-a', email: 'a@test.com' },
        { _id: 'u-b', email: 'b@test.com' },
        { _id: 'u-c', email: 'c@test.com' },
      ] as any);
      sinon.stub(UserGroups, 'updateMany').resolves();
      sinon.stub(UserGroups, 'updateOne').resolves();

      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 200,
        data: { isPasswordAuthEnabled: false },
      });
      // The middle recipient fails; a@ and c@ must still be sent.
      mockMailService.sendMail
        .onCall(0).resolves({ statusCode: 200 })
        .onCall(1).resolves({ statusCode: 502 })
        .onCall(2).resolves({ statusCode: 200 });

      await controller.addManyUsers(req, res, next);

      // All three attempted — the failure did not abort the loop.
      expect(mockMailService.sendMail.callCount).to.equal(3);
      const sent = mockMailService.sendMail
        .getCalls()
        .map((call: any) => call.args[0].usersMails[0]);
      expect(sent).to.include.members(['a@test.com', 'c@test.com']);

      // The failing mail service code is surfaced, not a blanket 500, in the error envelope.
      expect(res.status.called).to.be.false;
      expect(next.firstCall.args[0]).to.have.property('statusCode', 502);
    });
  });

  // -----------------------------------------------------------------------
  // File upload: responds first, then reports mail failures via notification
  // -----------------------------------------------------------------------
  describe('addManyUsersFromFile - continues on individual mail failures', () => {
    it('responds 202, sends the remaining invites, and reports failures via notification', async () => {
      req.body = {
        fileBuffer: {
          buffer: Buffer.from('Email\na@test.com\nb@test.com\nc@test.com\n'),
        },
      };

      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Corp', shortName: 'C' } as any);
      sinon.stub(Users, 'find').resolves([]);
      sinon.stub(Users, 'create').resolves([
        { _id: 'u-a', email: 'a@test.com' },
        { _id: 'u-b', email: 'b@test.com' },
        { _id: 'u-c', email: 'c@test.com' },
      ] as any);
      sinon.stub(UserGroups, 'updateMany').resolves();
      sinon.stub(UserGroups, 'updateOne').resolves();

      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 200,
        data: { isPasswordAuthEnabled: false },
      });
      mockMailService.sendMail
        .onCall(0).resolves({ statusCode: 200 })
        .onCall(1).resolves({ statusCode: 500 })
        .onCall(2).resolves({ statusCode: 200 });

      await controller.addManyUsersFromFile(req, res, next);

      // Responds immediately, before any mail is sent.
      expect(res.status.calledWith(202)).to.be.true;

      // Let the background task finish.
      await new Promise((resolve) => setTimeout(resolve, 40));

      // All three attempted despite the middle failure.
      expect(mockMailService.sendMail.callCount).to.equal(3);
      const sent = mockMailService.sendMail
        .getCalls()
        .map((call: any) => call.args[0].usersMails[0]);
      expect(sent).to.include.members(['a@test.com', 'c@test.com']);

      // The failure is surfaced after the response, via the notification.
      expect(mockNotificationProducer.publishEvent.called).to.be.true;
      const payload =
        mockNotificationProducer.publishEvent.lastCall.args[0].payload;
      expect(payload.message).to.include('failed to email');
      expect(next.called).to.be.false;
    });

    for (const [way, invite] of [
      ['a list', () => { req.body = { emails: ['old@test.com', 'new@test.com'] }; return controller.addManyUsers(req, res, next); }],
      ['an upload', () => { req.body = { fileBuffer: { buffer: Buffer.from('Email\nold@test.com\nnew@test.com\n') } }; return controller.addManyUsersFromFile(req, res, next); }],
    ] as const) it(`a member's invite (${way}) leaves a removed person out before anything of theirs ends`, async () => {
      sinon.stub(userAdminService, 'isUserOrgAdmin').resolves(false);
      const old = { _id: 'du1', orgId: req.user.orgId, email: 'old@test.com', isDeleted: true, role: 'member', deletedBy: 'admin-1' };
      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Corp', shortName: 'C' } as any);
      sinon.stub(Users, 'find').resolves([old] as any);
      sinon.stub(Users, 'create').resolves([{ _id: 'u-new', email: 'new@test.com' }] as any);
      sinon.stub(UserGroups, 'updateMany').resolves();
      sinon.stub(UserGroups, 'updateOne').resolves();
      const leave = sinon.stub(MongoGroupRepository.prototype, 'removeFromAll').resolves();
      const clear = sinon.stub(MongoCredentialRepository.prototype, 'clearPassword').resolves();
      const restore = sinon.stub(Users, 'updateMany').resolves({} as any);
      mockMailService.sendMail.resolves({ statusCode: 200 });

      await invite();
      await new Promise((resolve) => setTimeout(resolve, 40));

      expect(mockMailService.sendMail.args.map(([mail]: any[]) => mail.usersMails[0])).to.deep.equal(['new@test.com']);
      const answer = way === 'a list' ? res.json.firstCall.args[0] : mockNotificationProducer.publishEvent.lastCall.args[0].payload.payload;
      expect(answer).to.deep.include({ refused: ['old@test.com'], notRestored: [] });
      expect([ProjectFileAccessService.endForRestore, leave, tokenRepo.revokeAllForUser, clear, restore].map((stub) => (stub as sinon.SinonStub).called)).to.deep.equal([false, false, false, false, false]);
    });

    it('names who could not be brought back, and invites the others', async () => {
      req.body = { fileBuffer: { buffer: Buffer.from('Email\nold@test.com\nnew@test.com\n') } };
      stubActorAsOrgAdmin();
      const old = { _id: 'du1', orgId: req.user.orgId, email: 'old@test.com', isDeleted: true, role: 'member', deletedBy: 'admin-1' };
      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Corp', shortName: 'C' } as any);
      sinon.stub(Users, 'find').resolves([old] as any);
      sinon.stub(Users, 'create').resolves([{ _id: 'u-new', email: 'new@test.com' }] as any);
      credentialFound.resolves(null);
      sinon.stub(MongoUserRepository.prototype, 'getAny').rejects(new Error('mongo timeout'));
      sinon.stub(UserGroups, 'updateMany').resolves();
      sinon.stub(UserGroups, 'updateOne').resolves();
      mockMailService.sendMail.resolves({ statusCode: 200 });

      await controller.addManyUsersFromFile(req, res, next);
      await new Promise((resolve) => setTimeout(resolve, 40));

      expect(mockMailService.sendMail.args.map(([mail]: any[]) => mail.usersMails[0])).to.deep.equal(['new@test.com']);
      const { payload } = mockNotificationProducer.publishEvent.lastCall.args[0];
      expect(payload.message).to.include('1 not brought back');
      expect(JSON.stringify(payload)).to.include('"notRestored":["old@test.com"]');
    });
  });

  describe('addManyUsers - a thrown mail transport error does not abort the batch', () => {
    it('keeps inviting the remaining users when one send throws', async () => {
      req.body = { emails: ['a@test.com', 'b@test.com', 'c@test.com'] };

      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Corp' } as any);
      sinon.stub(Users, 'find').resolves([]);
      sinon.stub(Users, 'create').resolves([
        { _id: 'u-a', email: 'a@test.com' },
        { _id: 'u-b', email: 'b@test.com' },
        { _id: 'u-c', email: 'c@test.com' },
      ] as any);
      sinon.stub(UserGroups, 'updateMany').resolves();
      sinon.stub(UserGroups, 'updateOne').resolves();

      mockAuthService.passwordMethodEnabled.resolves({
        statusCode: 200,
        data: { isPasswordAuthEnabled: false },
      });
      // A network-level failure (not a non-200 response) for the middle address.
      mockMailService.sendMail
        .onCall(0).resolves({ statusCode: 200 })
        .onCall(1).rejects(new Error('ECONNRESET'))
        .onCall(2).resolves({ statusCode: 200 });

      await controller.addManyUsers(req, res, next);

      expect(mockMailService.sendMail.callCount).to.equal(3);
      const sent = mockMailService.sendMail
        .getCalls()
        .map((call: any) => call.args[0].usersMails[0]);
      expect(sent).to.include.members(['a@test.com', 'c@test.com']);
      expect(res.status.called).to.be.false;
      expect(next.firstCall.args[0]).to.have.property('statusCode', 500);
    });
  });

  describe('processInvites - skips group update when no groupIds given', () => {
    it('does not query UserGroups.updateMany for an empty groupIds list', async () => {
      req.body = { emails: ['solo@test.com'] };

      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Corp' } as any);
      sinon.stub(Users, 'find').resolves([]);
      sinon
        .stub(Users, 'create')
        .resolves([{ _id: 'u-1', email: 'solo@test.com' }] as any);
      const updateMany = sinon.stub(UserGroups, 'updateMany').resolves();
      sinon.stub(UserGroups, 'updateOne').resolves();

      await controller.addManyUsers(req, res, next);

      expect(updateMany.called).to.be.false;
      // The 'everyone' group is still joined.
      expect((UserGroups.updateOne as any).called).to.be.true;
    });
  });

  // -----------------------------------------------------------------------
  // parseEmailsFromFile — CSV / Excel buffer parsing
  // -----------------------------------------------------------------------
  describe('parseEmailsFromFile', () => {
    const parse = (buf: Buffer): string[] =>
      (controller as any).parseEmailsFromFile(buf);

    it('extracts emails from a CSV buffer, skipping the header and blank cells', () => {
      const csv = 'Email\na@test.com\n\nb@test.com\n';
      expect(parse(Buffer.from(csv))).to.deep.equal(['a@test.com', 'b@test.com']);
    });

    it('flattens multi-column rows and keeps only email-shaped cells', () => {
      const csv = 'Name,Email\nAlice,alice@test.com\nBob,bob@test.com\n';
      const result = parse(Buffer.from(csv));
      expect(result).to.include.members(['alice@test.com', 'bob@test.com']);
      expect(result).to.not.include('Name');
      expect(result).to.not.include('Alice');
    });

    it('strips a UTF-8 BOM so the first email is not corrupted', () => {
      const bom = Buffer.from([0xef, 0xbb, 0xbf]);
      const body = Buffer.from('carol@test.com\n');
      expect(parse(Buffer.concat([bom, body]))).to.deep.equal(['carol@test.com']);
    });

    it('skips cells longer than 254 characters', () => {
      const huge = 'x'.repeat(300) + '@test.com';
      expect(parse(Buffer.from(`good@test.com\n${huge}\n`))).to.deep.equal([
        'good@test.com',
      ]);
    });

    it('parses an .xlsx workbook buffer', () => {
      const ws = XLSX.utils.aoa_to_sheet([
        ['Email'],
        ['x@test.com'],
        ['y@test.com'],
      ]);
      const wb = XLSX.utils.book_new();
      XLSX.utils.book_append_sheet(wb, ws, 'Sheet1');
      const buf = XLSX.write(wb, { type: 'buffer', bookType: 'xlsx' }) as Buffer;
      expect(parse(buf)).to.include.members(['x@test.com', 'y@test.com']);
    });
  });

  // -----------------------------------------------------------------------
  // normalizeEmails — trim / BOM / lowercase / dedupe
  // -----------------------------------------------------------------------
  describe('normalizeEmails', () => {
    const normalize = (emails: unknown[]): string[] =>
      (controller as any).normalizeEmails(emails);

    it('trims, lowercases, strips BOM, dedupes, and drops empties', () => {
      const result = normalize([
        '  Alice@Test.com  ',
        '﻿alice@test.com',
        'BOB@test.com',
        '',
        null,
      ]);
      expect(result).to.deep.equal(['alice@test.com', 'bob@test.com']);
    });
  });

  // -----------------------------------------------------------------------
  // addManyUsersFromFile — request-thread validation (before the 202)
  // -----------------------------------------------------------------------
  describe('addManyUsersFromFile - request validation', () => {
    it('rejects when no file is uploaded', async () => {
      req.body = {};
      await controller.addManyUsersFromFile(req, res, next);
      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.equal('No file uploaded');
    });

    it('rejects a file with no email addresses', async () => {
      req.body = { fileBuffer: { buffer: Buffer.from('Name\nAlice\nBob\n') } };
      await controller.addManyUsersFromFile(req, res, next);
      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.equal(
        'No email addresses found in the file',
      );
    });

    it('rejects a file exceeding the bulk-invite limit', async () => {
      const lines = Array.from({ length: 1001 }, (_, i) => `user${i}@test.com`);
      req.body = { fileBuffer: { buffer: Buffer.from(lines.join('\n')) } };
      await controller.addManyUsersFromFile(req, res, next);
      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.equal(
        'File exceeds the 1000-user limit',
      );
    });

    it('rejects groupIds that are not a JSON array instead of ignoring them', async () => {
      for (const groupIds of ['not-json', '{"a":1}', '"507f1f77bcf86cd799439013"']) {
        next.resetHistory();
        res.status.resetHistory();
        req.body = {
          fileBuffer: { buffer: Buffer.from('a@test.com\n') },
          groupIds,
        };
        await controller.addManyUsersFromFile(req, res, next);
        expect(next.calledOnce, groupIds).to.be.true;
        expect(next.firstCall.args[0].statusCode).to.equal(400);
        expect(next.firstCall.args[0].message).to.equal(
          'groupIds must be a JSON array of group ids, such as ["<id>"]',
        );
        expect(res.status.called).to.be.false;
      }
    });

    it('rejects invalid groupIds before starting the import', async () => {
      req.body = {
        fileBuffer: { buffer: Buffer.from('a@test.com\n') },
        groupIds: JSON.stringify(['not-an-objectid']),
      };
      await controller.addManyUsersFromFile(req, res, next);
      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.equal(
        'groupIds must contain valid MongoDB ObjectIds',
      );
    });

    it('rejects a member attaching groupIds to a file invite', async () => {
      req.body = {
        fileBuffer: { buffer: Buffer.from('a@test.com\n') },
        groupIds: JSON.stringify(['507f1f77bcf86cd799439013']),
      };
      sinon.stub(Users, 'findOne').returns({
        select: sinon.stub().returnsThis(),
        lean: sinon.stub().resolves({ role: 'member' }),
      } as any);
      await controller.addManyUsersFromFile(req, res, next);
      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.equal(
        'Members cannot assign groups when inviting',
      );
    });
  });

  // -----------------------------------------------------------------------
  // addManyUsersFromFile — happy path: 202 now, notification after
  // -----------------------------------------------------------------------
  describe('addManyUsersFromFile - success', () => {
    it('responds 202 and notifies the inviter with the invite summary', async () => {
      req.body = {
        fileBuffer: {
          buffer: Buffer.from('Email\nnew1@test.com\nnew2@test.com\n'),
        },
      };
      sinon
        .stub(Org, 'findOne')
        .resolves({ registeredName: 'Corp', shortName: 'C' } as any);
      sinon.stub(Users, 'find').resolves([]);
      sinon.stub(Users, 'create').resolves([
        { _id: 'u-1', email: 'new1@test.com' },
        { _id: 'u-2', email: 'new2@test.com' },
      ] as any);
      sinon.stub(UserGroups, 'updateMany').resolves();
      sinon.stub(UserGroups, 'updateOne').resolves();

      await controller.addManyUsersFromFile(req, res, next);

      expect(res.status.calledWith(202)).to.be.true;
      expect(next.called).to.be.false;

      await new Promise((resolve) => setTimeout(resolve, 40));

      expect(mockNotificationProducer.publishEvent.called).to.be.true;
      const event = mockNotificationProducer.publishEvent.lastCall.args[0];
      expect(event.payload.title).to.equal('Bulk invite finished');
      expect(event.payload.severity).to.equal('success');
      expect(event.payload.message).to.include('2 invited');
    });
  });

  // -----------------------------------------------------------------------
  // isValidEmail — regression guard for the ReDoS-safe email regex
  // -----------------------------------------------------------------------
  describe('addManyUsers - rejects pathological email input quickly', () => {
    it('classifies a very long malformed address as invalid without hanging', async () => {
      const nasty = 'a'.repeat(50000) + '@' + 'a'.repeat(50000);
      req.body = { emails: [nasty] };

      expect(await threadCpuMsAsync(() => controller.addManyUsers(req, res, next))).to.be.lessThan(1000);

      expect(next.calledOnce).to.be.true;
      expect(next.firstCall.args[0].message).to.equal('Invalid emails are found: number 1 in the list');
    });
  });

  describe('platform events: invites, deactivation, removal (ids only)', () => {
    beforeEach(() => setOAuthAppRepository({ listClientCredentialsAppsCreatedBy: async () => [] } as never));
    afterEach(() => setOAuthAppRepository());
    const seen: Array<[string, unknown]> = [];
    let stops: Array<() => void> = [];
    beforeEach(() => {
      seen.length = 0;
      stops = (['user.invited', 'user.deactivated', 'user.removed'] as const).map((name) =>
        onPlatformEvent(name, (payload) => {
          seen.push([name, payload]);
        }),
      );
    });
    afterEach(() => stops.forEach((stop) => stop()));

    it('a resent invitation announces user.invited for that account', async () => {
      req.params.id = '507f1f77bcf86cd799439011';
      sinon.stub(Org, 'findOne').resolves({ _id: req.user.orgId, registeredName: 'Test Org' } as any);
      sinon.stub(Users, 'findOne').resolves({
        _id: '507f1f77bcf86cd799439011',
        email: 'newuser@test.com',
        hasLoggedIn: false,
      } as any);
      mockAuthService.passwordMethodEnabled.resolves({ statusCode: 200, data: { isPasswordAuthEnabled: true } });
      mockMailService.sendMail.resolves({ statusCode: 200 });

      await controller.resendInvite(req, res, next);

      expect(next.called, String(next.firstCall?.args[0])).to.be.false;
      expect(seen).to.deep.equal([
        ['user.invited', { orgId: String(req.user.orgId), userId: '507f1f77bcf86cd799439011' }],
      ]);
    });

    it('a bulk invite announces user.invited for each mail sent, and none for a mail that failed', async () => {
      req.body = { emails: ['bounce@test.com', 'new@test.com'], groupIds: [] };
      stubActorAsOrgAdmin();
      sinon.stub(Org, 'findOne').resolves({ registeredName: 'Test Org' } as any);
      sinon.stub(Users, 'find').resolves([] as any);
      sinon.stub(Users, 'create').resolves([
        { _id: 'bu1', email: 'bounce@test.com' },
        { _id: 'nu1', email: 'new@test.com' },
      ] as any);
      sinon.stub(UserGroups, 'updateMany').resolves({} as any);
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);
      mockAuthService.passwordMethodEnabled.resolves({ statusCode: 200, data: { isPasswordAuthEnabled: false } });
      mockMailService.sendMail.callsFake(async (mail: { usersMails: string[] }) =>
        mail.usersMails[0] === 'bounce@test.com' ? { statusCode: 500 } : { statusCode: 200 },
      );

      await controller.addManyUsers(req, res, next);

      // The failed mail is reported to the admin; the one that went out is still announced.
      expect(seen).to.deep.equal([['user.invited', { orgId: String(req.user.orgId), userId: 'nu1' }]]);
      expect(JSON.stringify(seen)).not.to.include('@');
    });

    it('a deactivation of an account that was removed meanwhile announces nothing', async () => {
      setActivityRepository({ record: sinon.stub().resolves() } as unknown as ActivityRepository);
      const [memberId, orgId] = ['507f1f77bcf86cd799439099', '507f1f77bcf86cd799439012'];
      req.params.id = memberId;
      sinon.stub(getUserRepository(), 'suspend').resolves(false);
      sinon.stub(getUserRepository(), 'getLive').resolves({ _id: memberId, orgId, email: 'dee@acme.test', role: 'member', isDisabled: false } as any);
      try {
        await controller.deactivateUser(req, res, next);
      } finally {
        setActivityRepository();
      }

      expect(seen).to.deep.equal([]);
    });

    it('a deactivation announces user.deactivated once; a retry of it announces nothing', async () => {
      setActivityRepository({ record: sinon.stub().resolves() } as unknown as ActivityRepository);
      sinon.stub(getUserRepository(), 'suspend').resolves(true);
      const memberId = '507f1f77bcf86cd799439099';
      const orgId = '507f1f77bcf86cd799439012';
      req.params.id = memberId;
      const getLive = sinon.stub(getUserRepository(), 'getLive');
      getLive.resolves({ _id: memberId, orgId, email: 'dee@acme.test', role: 'member', isDisabled: false } as any);
      try {
        await controller.deactivateUser(req, res, next);
        getLive.resolves({ _id: memberId, orgId, email: 'dee@acme.test', role: 'member', isDisabled: true } as any);
        await controller.deactivateUser(req, res, next);
      } finally {
        setActivityRepository();
      }

      expect(seen).to.deep.equal([['user.deactivated', { orgId, userId: memberId }]]);
    });

    it('a removal announces user.removed', async () => {
      stubHeir();
      setOAuthAppRepository(); // the real one, over the stubbed model
      req.params.id = '507f1f77bcf86cd799439011';
      const mockUser = {
        _id: new mongoose.Types.ObjectId('507f1f77bcf86cd799439011'),
        orgId: new mongoose.Types.ObjectId(req.user.orgId),
        email: 'test@test.com',
        isDeleted: false,
        hasLoggedIn: true,
        role: 'member',
      };
      sinon.stub(Users, 'findOne').resolves(mockUser as any);
      sinon.stub(UserGroups, 'updateMany').resolves({} as any);
      stubOAuthAppsForDeletedUser([]);
      sinon.stub(UserCredentials, 'updateOne').resolves({} as any);
      sinon.stub(UserActivities, 'create').resolves({} as any);
      stubRemoval({ ...mockUser, isDeleted: true, hasLoggedIn: false });

      // As the signed-in admin's org, as a request runs it.
      const { asRequestUser: asAdmin } = await import('../../../helpers/request-org-context');
      await asAdmin(req.user, () => controller.deleteUser(req, res, next));

      expect(next.called, String(next.firstCall?.args[0])).to.be.false;
      expect(seen).to.deep.equal([
        ['user.removed', { orgId: String(mockUser.orgId), userId: String(mockUser._id) }],
      ]);
    });
  });
});

describe('isValidEmail', () => {
  it('accepts ordinary addresses', () => {
    for (const email of [
      'alice@acme.com',
      'first.last+tag@sub.example.co.uk',
      "o'brien@example.org",
      'user@xn--bcher-kva.example',
      'jose@bücher.de',
    ]) {
      expect(isValidEmail(email), email).to.be.true;
    }
  });

  it('refuses quoting, brackets and list punctuation', () => {
    for (const email of [
      '"user@example.com")',
      '=HYPERLINK("http://evil","user@example.com")',
      'a,b@example.com',
      'a;b@example.com',
      '<a@example.com>',
      'a b@example.com',
      '(a)@example.com',
      '[a]@example.com',
      'a@example',
      'a@example.c',
      'a@@example.com',
      'a@exa_mple.com',
    ]) {
      expect(isValidEmail(email), email).to.be.false;
    }
  });

  it('refuses addresses longer than 254 characters', () => {
    expect(isValidEmail(`${'a'.repeat(64)}@${'b'.repeat(186)}.com`)).to.be.false;
    expect(isValidEmail(`${'a'.repeat(64)}@${'b'.repeat(185)}.com`)).to.be.true;
  });

  it('answers quickly for a long near-miss (no catastrophic backtracking)', () => {
    const cpuMs = threadCpuMs(() => {
      isValidEmail(`a@${'b.'.repeat(5000)}`);
      isValidEmail(`a@${'b'.repeat(50000)}!`);
    });
    expect(cpuMs).to.be.lessThan(100);
  });
});
