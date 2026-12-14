import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import crypto from 'crypto'
import { Types } from 'mongoose'
import { OAuthDeviceService } from '../../../../src/modules/oauth_provider/services/oauth.device.service'
import { ScopeValidatorService } from '../../../../src/modules/oauth_provider/services/scope.validator.service'
import { FirstPartyDeviceAppService } from '../../../../src/modules/oauth_provider/services/oauth.first_party_device.service'
import {
  OAuthDeviceCode,
  OAuthDeviceCodeStatus,
} from '../../../../src/modules/oauth_provider/schema/oauth.device_code.schema'
import { OAuthGrantType } from '../../../../src/modules/oauth_provider/schema/oauth.app.schema'
import {
  DeviceGrantError,
  InvalidGrantError,
  InvalidClientError,
  UnsupportedGrantTypeError,
  UnauthorizedClientError,
} from '../../../../src/libs/errors/oauth.errors'
import { BadRequestError, NotFoundError } from '../../../../src/libs/errors/http.errors'
import { Users } from '../../../../src/modules/user_management/schema/users.schema'
import { Org } from '../../../../src/modules/user_management/schema/org.schema'
import { createMockLogger, createSnakeCaseLogKeyGuard, MockLogger } from '../../../helpers/mock-logger'
import { asRequestUser } from '../../../helpers/request-org-context'
import { setIdentityLookup, type IdentityLookup } from '../../../../src/libs/repositories/identity-lookup'
import { setOAuthTokenRepository, type OAuthTokenRepository } from '../../../../src/libs/repositories/oauth-token'

function sha256Hex(value: string): string {
  return crypto.createHash('sha256').update(value).digest('hex')
}

describe('OAuthDeviceService', () => {
  // Stubs a Mongoose `findOne(...).select().lean().exec()` chain resolving to `doc`.
  type LookupChain = { select: sinon.SinonStub; lean: sinon.SinonStub; exec: sinon.SinonStub }
  const stubLookup = (model: { findOne(...args: unknown[]): unknown }, doc: object | null) => {
    const chain: LookupChain = {
      select: sinon.stub().returnsThis(),
      lean: sinon.stub().returnsThis(),
      exec: sinon.stub().resolves(doc),
    }
    return sinon.stub(model, 'findOne').returns(chain)
  }

  let service: OAuthDeviceService
  let mockLogger: MockLogger
  let mockOAuthAppService: any
  let mockOAuthTokenService: any
  let mockScopeValidatorService: any
  let mockFirstPartyDeviceAppService: any

  const app = {
    clientId: 'cid',
    isConfidential: false,
    allowedScopes: ['user:read'],
    allowedGrantTypes: [OAuthGrantType.DEVICE_CODE],
    name: 'CLI',
    isDynamic: true, // usable from every org; the cross-org case below uses a private app
  }

  beforeEach(() => {
    delete process.env.PIPESHUB_ENABLE_DEVICE_GRANT
    mockOAuthAppService = {
      getAppByClientId: sinon.stub().resolves(app),
      isGrantTypeAllowed: sinon.stub().returns(true),
      verifyClientCredentials: sinon.stub(),
    }
    mockOAuthTokenService = {
      generateTokens: sinon.stub().resolves({
        accessToken: 'at',
        tokenType: 'Bearer',
        expiresIn: 3600,
        scope: 'user:read',
        refreshToken: 'rt',
      }),
    }
    mockScopeValidatorService = {
      parseScopes: sinon.stub().returns(['user:read']),
      validateScopesForApp: sinon.stub(),
      resolveGrantedScopes: sinon.stub().returns({ granted: ['user:read'], notGranted: [] }),
      getScopeDefinitions: sinon.stub().returns([{ name: 'user:read' }]),
      getGrantedScopes: sinon.stub().callsFake((requested: string[], allowed: string[]) =>
        new ScopeValidatorService().getGrantedScopes(requested, allowed),
      ),
    }
    mockFirstPartyDeviceAppService = {
      getOrCreate: sinon.stub().resolves('pipeshub-agent'),
      resolveScopes: sinon.stub().returns(['user:read']),
      // The real cap, over the stubbed preset.
      capScopes(a: any) {
        return FirstPartyDeviceAppService.prototype.capScopes.call(this as any, a)
      },
    }
    mockLogger = createMockLogger()
    service = new OAuthDeviceService(
      mockLogger as any,
      mockOAuthAppService,
      mockOAuthTokenService,
      mockScopeValidatorService,
      mockFirstPartyDeviceAppService,
    )
  })

  const snakeCaseKeys = createSnakeCaseLogKeyGuard()
  after(() => snakeCaseKeys.report())

  afterEach(function () {
    snakeCaseKeys.check(this, mockLogger)
    sinon.restore()
    delete process.env.PIPESHUB_ENABLE_DEVICE_GRANT
  })

  // The consent page and the decision run in the signed-in person's org: the login is brought there before it is looked up.
  for (const step of ['getConsentData', 'approve'] as const) {
    it(`${step}: asks the lookup to bring the user code's login into the caller's org before reading it`, async () => {
      const calls: string[] = []
      setIdentityLookup({
        adoptDevice: async (code: string) => {
          calls.push(`adopt ${code}`)
        },
      } as unknown as IdentityLookup)
      setOAuthTokenRepository({
        findDeviceByUserCode: async (code: string) => {
          calls.push(`find ${code}`)
          return null
        },
      } as unknown as OAuthTokenRepository)
      try {
        const run =
          step === 'approve'
            ? service.approve('abcd-efgh', 'u1', 'org-b', 'granted')
            : service.getConsentData('abcd-efgh')
        await run.then(
          () => expect.fail('an unknown code is refused'),
          (e: unknown) => expect(e).to.be.instanceOf(NotFoundError),
        )
      } finally {
        setIdentityLookup()
        setOAuthTokenRepository()
      }
      const key = sha256Hex('ABCDEFGH')
      expect(calls).to.deep.equal([`adopt ${key}`, `find ${key}`, 'find ABCDEFGH'])
    })
  }

  it('should create a device authorization', async () => {
    sinon.stub(OAuthDeviceCode, 'create').resolves({} as any)
    const result = await service.createAuthorization(
      'cid',
      'user:read',
      'http://localhost:3000',
    )
    expect(result.device_code).to.have.length.greaterThan(16)
    expect(result.user_code).to.match(/^[A-Z0-9]{4}-[A-Z0-9]{4}$/)
    expect(result.verification_uri).to.equal('http://localhost:3000/oauth/device')
    expect(result.interval).to.equal(5)
  })

  it('should store only the requested scopes the app allows', async () => {
    const create = sinon.stub(OAuthDeviceCode, 'create').resolves({} as any)
    const realService = new OAuthDeviceService(
      mockLogger as any,
      mockOAuthAppService,
      mockOAuthTokenService,
      new ScopeValidatorService(),
      mockFirstPartyDeviceAppService,
    )
    await realService.createAuthorization(
      'cid',
      'user:read agent:read',
      'http://localhost:3000',
    )
    expect(create.firstCall.args[0]!.scopes).to.deep.equal(['user:read'])
  })

  it('should not reset lastPolledAt when rejecting a fast poll', async () => {
    const original = new Date(Date.now() - 1000)
    const record: any = {
      status: OAuthDeviceCodeStatus.PENDING,
      expiresAt: new Date(Date.now() + 60_000),
      interval: 5,
      lastPolledAt: original,
      save: sinon.stub().resolves(),
    }
    sinon.stub(OAuthDeviceCode, 'findOne').resolves(record)

    try {
      await service.poll('cid', undefined, 'device-code')
      expect.fail('should have thrown')
    } catch (err) {
      expect(err).to.be.instanceOf(DeviceGrantError)
      expect((err as DeviceGrantError).oauthError).to.equal('slow_down')
    }
    expect(record.lastPolledAt).to.equal(original)
    expect(record.save.called).to.be.false
  })

  it('should return authorization_pending while the user has not approved', async () => {
    sinon.stub(OAuthDeviceCode, 'findOne').resolves({
      status: OAuthDeviceCodeStatus.PENDING,
      expiresAt: new Date(Date.now() + 60_000),
      interval: 5,
      lastPolledAt: undefined,
      save: sinon.stub().resolves(),
    } as any)
    sinon.stub(OAuthDeviceCode, 'updateOne').resolves({} as any)

    try {
      await service.poll('cid', undefined, 'device-code')
      expect.fail('should have thrown')
    } catch (err) {
      expect(err).to.be.instanceOf(DeviceGrantError)
      expect((err as DeviceGrantError).oauthError).to.equal(
        'authorization_pending',
      )
    }
  })

  it('should mint a user-identity token after approval', async () => {
    const userId = new Types.ObjectId()
    const orgId = new Types.ObjectId()
    const recordId = new Types.ObjectId()
    sinon.stub(OAuthDeviceCode, 'findOne').resolves({
      _id: recordId,
      status: OAuthDeviceCodeStatus.APPROVED,
      expiresAt: new Date(Date.now() + 60_000),
      userId,
      orgId,
      scopes: ['user:read'],
      clientId: 'cid',
    } as any)
    stubLookup(Users, { fullName: 'Ada' })
    stubLookup(Org, { accountType: 'business' })
    sinon.stub(OAuthDeviceCode, 'findOneAndDelete').callsFake((query: any) => {
      expect(query.status).to.equal(OAuthDeviceCodeStatus.APPROVED)
      expect(query.expiresAt.$gt).to.be.instanceOf(Date)
      return Promise.resolve({
        _id: recordId,
        status: OAuthDeviceCodeStatus.APPROVED,
        userId,
        orgId,
        scopes: ['user:read'],
        clientId: 'cid',
      }) as any
    })

    const tokens = await service.poll('cid', undefined, 'device-code')
    expect(tokens.access_token).to.equal('at')
    expect(mockOAuthTokenService.generateTokens.firstCall.args[1]).to.equal(
      userId.toString(),
    )
    expect(mockOAuthTokenService.generateTokens.firstCall.args[2]).to.equal(
      orgId.toString(),
    )
    expect(mockOAuthTokenService.generateTokens.firstCall.args[1]).to.not.equal(
      null,
    )
  })

  it('stores the limit at creation and refuses approval and poll once the app limit narrows', async () => {
    const shown = { apps: [], recordGroups: [], records: ['f1'] };
    const create = sinon.stub(OAuthDeviceCode, 'create').resolves({} as any);
    mockOAuthAppService.getAppByClientId.resolves({ ...app, knowledgeLimit: shown });
    await service.createAuthorization('cid', 'user:read', 'http://localhost:3000');
    expect((create.firstCall.args[0] as any).knowledgeLimit).to.deep.equal(shown);

    const pending: any = {
      _id: new Types.ObjectId(),
      status: OAuthDeviceCodeStatus.PENDING,
      expiresAt: new Date(Date.now() + 60_000),
      clientId: 'cid',
      knowledgeLimit: shown,
      scopes: ['user:read'],
    };
    const findOne = sinon.stub(OAuthDeviceCode, 'findOne').resolves(pending);
    const update = sinon.stub(OAuthDeviceCode, 'updateOne').resolves({ matchedCount: 1 } as any);
    const ids = [new Types.ObjectId().toString(), new Types.ObjectId().toString()];
    // the consent route runs as the person approving, in their org
    const asApprover = <T>(fn: () => T): T => asRequestUser({ userId: ids[0], orgId: ids[1] }, fn);
    await asApprover(() => service.approve('ABCD-EFGH', ids[0]!, ids[1]!, 'granted'));
    expect((update.firstCall.args[1] as any).$set.status).to.equal(OAuthDeviceCodeStatus.APPROVED);

    mockOAuthAppService.getAppByClientId.resolves({
      ...app,
      knowledgeLimit: { apps: [], recordGroups: [], records: [] },
    });
    update.resetHistory();
    findOne.resolves({ ...pending });
    try {
      await asApprover(() => service.approve('ABCD-EFGH', ids[0]!, ids[1]!, 'granted'));
      expect.fail('should have thrown');
    } catch (err) {
      expect(err).to.be.instanceOf(InvalidGrantError);
    }
    expect(update.called).to.equal(false);

    const approved = { ...pending, status: OAuthDeviceCodeStatus.APPROVED, _id: new Types.ObjectId(), userId: new Types.ObjectId(), orgId: new Types.ObjectId() };
    findOne.resolves(approved);
    sinon.stub(OAuthDeviceCode, 'findOneAndDelete').resolves(approved as any);
    try {
      await service.poll('cid', undefined, 'device-code');
      expect.fail('should have thrown');
    } catch (err) {
      expect(err).to.be.instanceOf(InvalidGrantError);
    }
    expect(mockOAuthTokenService.generateTokens.called).to.be.false;
  });

  it('approves and mints with the limit shown at consent when the app limit has widened since', async () => {
    const shown = { apps: [], recordGroups: [], records: ['f1'] };
    mockOAuthAppService.getAppByClientId.resolves({ ...app, knowledgeLimit: undefined });
    const pending: any = {
      status: OAuthDeviceCodeStatus.PENDING,
      expiresAt: new Date(Date.now() + 60_000),
      clientId: 'cid',
      knowledgeLimit: shown,
      scopes: ['user:read'],
    };
    const findOne = sinon.stub(OAuthDeviceCode, 'findOne').resolves(pending);
    const update = sinon.stub(OAuthDeviceCode, 'updateOne').resolves({ matchedCount: 1 } as any);
    const [approver, approverOrg] = [new Types.ObjectId().toString(), new Types.ObjectId().toString()];
    await asRequestUser({ userId: approver, orgId: approverOrg }, () =>
      service.approve('ABCD-EFGH', approver, approverOrg, 'granted'),
    );
    expect((update.firstCall.args[1] as any).$set.status).to.equal(OAuthDeviceCodeStatus.APPROVED);

    const approved = { ...pending, status: OAuthDeviceCodeStatus.APPROVED, _id: new Types.ObjectId(), userId: new Types.ObjectId(), orgId: new Types.ObjectId() };
    findOne.resolves(approved);
    sinon.stub(OAuthDeviceCode, 'findOneAndDelete').resolves(approved as any);
    stubLookup(Users, { fullName: 'Ada' });
    stubLookup(Org, { accountType: 'business' });

    await service.poll('cid', undefined, 'device-code');

    expect(mockOAuthTokenService.generateTokens.firstCall.args[7]).to.deep.include({
      recheckAppScopes: true,
      grantedKnowledgeLimit: shown,
    });
  });

  it('should drop scopes the app lost between approval and poll', async () => {
    const userId = new Types.ObjectId()
    const orgId = new Types.ObjectId()
    const approved = {
      _id: new Types.ObjectId(),
      status: OAuthDeviceCodeStatus.APPROVED,
      expiresAt: new Date(Date.now() + 60_000),
      userId,
      orgId,
      scopes: ['user:read', 'kb:read'],
      clientId: 'cid',
    }
    sinon.stub(OAuthDeviceCode, 'findOne').resolves(approved as any)
    sinon.stub(OAuthDeviceCode, 'findOneAndDelete').resolves(approved as any)
    stubLookup(Users, { fullName: 'Ada' })
    stubLookup(Org, { accountType: 'business' })

    await service.poll('cid', undefined, 'device-code')

    expect(mockOAuthTokenService.generateTokens.firstCall.args[3]).to.deep.equal(['user:read'])
  })

  for (const gone of ['user', 'org'] as const) {
    it(`should refuse to mint tokens when the approving ${gone} was deleted before the poll`, async () => {
      const userId = new Types.ObjectId()
      const orgId = new Types.ObjectId()
      const record = {
        _id: new Types.ObjectId(),
        status: OAuthDeviceCodeStatus.APPROVED,
        expiresAt: new Date(Date.now() + 60_000),
        userId,
        orgId,
        scopes: ['user:read'],
        clientId: 'cid',
      }
      sinon.stub(OAuthDeviceCode, 'findOne').resolves(record as any)
      sinon.stub(OAuthDeviceCode, 'findOneAndDelete').resolves(record as any)
      stubLookup(Users, gone === 'user' ? null : { fullName: 'Ada' })
      stubLookup(Org, gone === 'org' ? null : { accountType: 'business' })

      try {
        await service.poll('cid', undefined, 'device-code')
        expect.fail('should have thrown')
      } catch (err) {
        expect(err).to.be.instanceOf(DeviceGrantError)
        expect((err as DeviceGrantError).oauthError).to.equal('access_denied')
      }
      expect(mockOAuthTokenService.generateTokens.called).to.be.false
    })
  }

  it('should not mint tokens when a concurrent poll already claimed the code', async () => {
    const userId = new Types.ObjectId()
    const orgId = new Types.ObjectId()
    const recordId = new Types.ObjectId()
    sinon.stub(OAuthDeviceCode, 'findOne').resolves({
      _id: recordId,
      status: OAuthDeviceCodeStatus.APPROVED,
      expiresAt: new Date(Date.now() + 60_000),
      userId,
      orgId,
      scopes: ['user:read'],
      clientId: 'cid',
    } as any)
    sinon.stub(OAuthDeviceCode, 'findOneAndDelete').resolves(null)

    try {
      await service.poll('cid', undefined, 'device-code')
      expect.fail('should have thrown')
    } catch (err) {
      expect(err).to.be.instanceOf(InvalidGrantError)
    }
    expect(mockOAuthTokenService.generateTokens.called).to.be.false
  })

  it('should not mint tokens when the code expires between lookup and claim', async () => {
    const userId = new Types.ObjectId()
    const orgId = new Types.ObjectId()
    const recordId = new Types.ObjectId()
    sinon.stub(OAuthDeviceCode, 'findOne').resolves({
      _id: recordId,
      status: OAuthDeviceCodeStatus.APPROVED,
      expiresAt: new Date(Date.now() + 60_000),
      userId,
      orgId,
      scopes: ['user:read'],
      clientId: 'cid',
    } as any)
    sinon.stub(OAuthDeviceCode, 'findOneAndDelete').resolves(null)

    try {
      await service.poll('cid', undefined, 'device-code')
      expect.fail('should have thrown')
    } catch (err) {
      expect(err).to.be.instanceOf(InvalidGrantError)
    }
    expect(mockOAuthTokenService.generateTokens.called).to.be.false
  })

  it('should ensure the first-party device app before starting login', async () => {
    sinon.stub(OAuthDeviceCode, 'create').resolves({} as any)
    await service.createAuthorization(
      'pipeshub-agent',
      'user:read',
      'http://localhost:3000',
    )
    expect(mockFirstPartyDeviceAppService.getOrCreate.calledOnce).to.be.true
    expect(mockOAuthAppService.getAppByClientId.calledWith('pipeshub-agent')).to.be
      .true
  })

  it('should cap first-party device logins to the current scopes, not the list the app stored', async () => {
    // Created while MCP_SCOPES allowed code:write; the cap has narrowed since, and the stored list only grows.
    mockOAuthAppService.getAppByClientId.resolves({
      ...app, clientId: 'pipeshub-agent', allowedScopes: ['user:read', 'code:write'],
    })
    const create = sinon.stub(OAuthDeviceCode, 'create').resolves({} as any)
    const realService = new OAuthDeviceService(
      mockLogger as any,
      mockOAuthAppService,
      mockOAuthTokenService,
      new ScopeValidatorService(),
      mockFirstPartyDeviceAppService,
    )
    await realService.createAuthorization('pipeshub-agent', 'user:read code:write', 'http://localhost:3000')
    await realService.createAuthorization('pipeshub-agent', undefined, 'http://localhost:3000')
    expect(create.firstCall.args[0]!.scopes).to.deep.equal(['user:read'])
    expect(create.secondCall.args[0]!.scopes).to.deep.equal(['user:read'])
    // Another app keeps its own list.
    mockOAuthAppService.getAppByClientId.resolves({ ...app, allowedScopes: ['user:read', 'code:write'] })
    await realService.createAuthorization('cid', 'user:read code:write', 'http://localhost:3000')
    expect(create.thirdCall.args[0]!.scopes).to.deep.equal(['user:read', 'code:write'])
  })

  it('should not mint a scope MCP_SCOPES dropped between creating a first-party code and its poll', async () => {
    const agent = { ...app, clientId: 'pipeshub-agent', allowedScopes: ['user:read', 'code:write'] }
    mockOAuthAppService.getAppByClientId.resolves(agent)
    const realService = new OAuthDeviceService(
      mockLogger as any,
      mockOAuthAppService,
      mockOAuthTokenService,
      new ScopeValidatorService(),
      mockFirstPartyDeviceAppService,
    )
    mockFirstPartyDeviceAppService.resolveScopes.returns(['user:read', 'code:write'])
    const create = sinon.stub(OAuthDeviceCode, 'create').resolves({} as any)
    await realService.createAuthorization('pipeshub-agent', 'user:read code:write', 'http://localhost:3000')
    const stored = create.firstCall.args[0]!.scopes
    expect(stored).to.deep.equal(['user:read', 'code:write'])

    // The operator narrows MCP_SCOPES (and restarts) before the person approves and the agent polls.
    mockFirstPartyDeviceAppService.resolveScopes.returns(['user:read'])
    const approved = {
      _id: new Types.ObjectId(),
      status: OAuthDeviceCodeStatus.APPROVED,
      expiresAt: new Date(Date.now() + 60_000),
      userId: new Types.ObjectId(),
      orgId: new Types.ObjectId(),
      scopes: stored,
      clientId: 'pipeshub-agent',
    }
    sinon.stub(OAuthDeviceCode, 'findOne').resolves(approved as any)
    sinon.stub(OAuthDeviceCode, 'findOneAndDelete').resolves(approved as any)
    stubLookup(Users, { fullName: 'Ada' })
    stubLookup(Org, { accountType: 'business' })

    await realService.poll('pipeshub-agent', undefined, 'device-code')

    expect(mockOAuthTokenService.generateTokens.firstCall.args[3]).to.deep.equal(['user:read'])
  })

  it('should not ensure the first-party app for other client_ids', async () => {
    sinon.stub(OAuthDeviceCode, 'create').resolves({} as any)
    await service.createAuthorization(
      'cid',
      'user:read',
      'http://localhost:3000',
    )
    expect(mockFirstPartyDeviceAppService.getOrCreate.called).to.be.false
  })

  it('should reject first-party login when the instance has no org', async () => {
    mockFirstPartyDeviceAppService.getOrCreate.resolves(null)
    try {
      await service.createAuthorization(
        'pipeshub-agent',
        'user:read',
        'http://localhost:3000',
      )
      expect.fail('should have thrown')
    } catch (err) {
      expect(err).to.be.instanceOf(InvalidClientError)
    }
    expect(mockOAuthAppService.getAppByClientId.called).to.be.false
  })

  it('should refuse create when PIPESHUB_ENABLE_DEVICE_GRANT is false', async () => {
    process.env.PIPESHUB_ENABLE_DEVICE_GRANT = 'false'
    try {
      await service.createAuthorization(
        'cid',
        'user:read',
        'http://localhost:3000',
      )
      expect.fail('should have thrown')
    } catch (err) {
      expect(err).to.be.instanceOf(UnsupportedGrantTypeError)
    }
    expect(mockOAuthAppService.getAppByClientId.called).to.be.false
  })

  // RFC 6749 §5.2: the grant exists here, this client may not use it.
  for (const [step, run] of [
    ['create', () => service.createAuthorization('cid', 'user:read', 'http://localhost:3000')],
    ['poll', () => service.poll('cid', undefined, 'device-code')],
  ] as const) {
    it(`should refuse ${step} for an app without the device_code grant as unauthorized_client`, async () => {
      mockOAuthAppService.isGrantTypeAllowed.returns(false)
      const err = await run().then(() => expect.fail('should have thrown'), (e: unknown) => e)
      expect(err).to.be.instanceOf(UnauthorizedClientError)
    })
  }

  it('should store a SHA-256 of device_code and of the hyphen-free user_code', async () => {
    const create = sinon.stub(OAuthDeviceCode, 'create').resolves({} as any)
    const result = await service.createAuthorization(
      'cid',
      'user:read',
      'http://localhost:3000',
    )
    const stored = create.firstCall.args[0] as {
      deviceCodeHash: string
      userCode: string
    }
    expect(stored.deviceCodeHash).to.equal(sha256Hex(result.device_code))
    expect(stored.deviceCodeHash).to.not.equal(result.device_code)
    expect(result.user_code).to.match(/^[A-Z0-9]{4}-[A-Z0-9]{4}$/)
    expect(stored.userCode).to.equal(sha256Hex(result.user_code.replace('-', '')))
    expect(stored.userCode).to.not.include(result.user_code.replace('-', ''))
  })

  it('should not log device_code or user_code', async () => {
    sinon.stub(OAuthDeviceCode, 'create').resolves({} as any)
    const result = await service.createAuthorization(
      'cid',
      'user:read',
      'http://localhost:3000',
    )
    const logged = JSON.stringify(mockLogger.info.args)
    expect(logged).to.not.include(result.device_code)
    expect(logged).to.not.include(result.user_code)
  })

  it('should look up polls by hashed device_code, not plaintext', async () => {
    const plaintext = 'plaintext-device-code'
    const findOne = sinon.stub(OAuthDeviceCode, 'findOne').resolves({
      status: OAuthDeviceCodeStatus.PENDING,
      expiresAt: new Date(Date.now() + 60_000),
      interval: 5,
      lastPolledAt: undefined,
      save: sinon.stub().resolves(),
    } as any)
    sinon.stub(OAuthDeviceCode, 'updateOne').resolves({} as any)
    try {
      await service.poll('cid', undefined, plaintext)
      expect.fail('should have thrown')
    } catch (err) {
      expect(err).to.be.instanceOf(DeviceGrantError)
    }
    expect(findOne.firstCall.args[0]!.deviceCodeHash).to.deep.equal({
      $eq: sha256Hex(plaintext),
    })
    expect(findOne.firstCall.args[0]!.deviceCodeHash.$eq).to.not.equal(plaintext)
  })

  it('should reject a missing device_code before lookup', async () => {
    try {
      await service.poll('cid', undefined, '')
      expect.fail('should have thrown')
    } catch (err) {
      expect(err).to.be.instanceOf(InvalidGrantError)
    }
    expect(mockOAuthAppService.getAppByClientId.called).to.be.false
  })

  it('should return expired_token when the device_code is unknown or expired', async () => {
    sinon.stub(OAuthDeviceCode, 'findOne').resolves(null)
    try {
      await service.poll('cid', undefined, 'device-code')
      expect.fail('should have thrown')
    } catch (err) {
      expect(err).to.be.instanceOf(DeviceGrantError)
      expect((err as DeviceGrantError).oauthError).to.equal('expired_token')
    }
  })

  it('should return access_denied when the user denied the request', async () => {
    sinon.stub(OAuthDeviceCode, 'findOne').resolves({
      status: OAuthDeviceCodeStatus.DENIED,
      expiresAt: new Date(Date.now() + 60_000),
    } as any)
    try {
      await service.poll('cid', undefined, 'device-code')
      expect.fail('should have thrown')
    } catch (err) {
      expect(err).to.be.instanceOf(DeviceGrantError)
      expect((err as DeviceGrantError).oauthError).to.equal('access_denied')
    }
    expect(mockOAuthTokenService.generateTokens.called).to.be.false
  })

  it('should require client_secret for confidential clients', async () => {
    mockOAuthAppService.getAppByClientId.resolves({
      ...app,
      isConfidential: true,
    })
    try {
      await service.poll('cid', undefined, 'device-code')
      expect.fail('should have thrown')
    } catch (err) {
      expect(err).to.be.instanceOf(InvalidClientError)
    }
    expect(mockOAuthAppService.verifyClientCredentials.called).to.be.false
  })

  it('should poll a public client without a secret', async () => {
    sinon.stub(OAuthDeviceCode, 'findOne').resolves({
      status: OAuthDeviceCodeStatus.PENDING,
      expiresAt: new Date(Date.now() + 60_000),
      interval: 5,
      lastPolledAt: undefined,
      save: sinon.stub().resolves(),
    } as any)
    sinon.stub(OAuthDeviceCode, 'updateOne').resolves({} as any)
    try {
      await service.poll('cid', undefined, 'device-code')
      expect.fail('should have thrown')
    } catch (err) {
      expect((err as DeviceGrantError).oauthError).to.equal(
        'authorization_pending',
      )
    }
    expect(mockOAuthAppService.verifyClientCredentials.called).to.be.false
  })

  it('should set userId and orgId on grant, and not on deny', async () => {
    const userId = new Types.ObjectId().toString()
    const orgId = new Types.ObjectId().toString()
    const grantedId = new Types.ObjectId()
    const deniedId = new Types.ObjectId()
    const pending = (_id: Types.ObjectId): any => ({
      _id,
      status: OAuthDeviceCodeStatus.PENDING,
      expiresAt: new Date(Date.now() + 60_000),
      clientId: 'cid',
    })
    const findOne = sinon.stub(OAuthDeviceCode, 'findOne')
    findOne.onFirstCall().resolves(pending(grantedId))
    findOne.onSecondCall().resolves(pending(deniedId))
    const update = sinon.stub(OAuthDeviceCode, 'updateOne').resolves({ matchedCount: 1 } as any)

    await asRequestUser({ userId, orgId }, () => service.approve('ABCD-EFGH', userId, orgId, 'granted'))
    // only a pending request, or one this person already approved
    const filter = update.firstCall.args[0] as any
    expect(filter._id).to.deep.equal(grantedId)
    expect(filter.$or[0]).to.deep.equal({ status: OAuthDeviceCodeStatus.PENDING })
    const granted = (update.firstCall.args[1] as any).$set
    expect(granted.status).to.equal(OAuthDeviceCodeStatus.APPROVED)
    expect(granted.userId.toString()).to.equal(userId)
    expect(granted.orgId.toString()).to.equal(orgId)

    await service.approve('ABCD-EFGH', userId, orgId, 'denied')
    expect(update.secondCall.args[0]).to.deep.equal({
      _id: deniedId,
      status: { $in: [OAuthDeviceCodeStatus.PENDING, OAuthDeviceCodeStatus.DENIED] },
    })
    const denied = (update.secondCall.args[1] as any).$set
    expect(denied.status).to.equal(OAuthDeviceCodeStatus.DENIED)
    expect(denied.userId).to.equal(undefined)
    expect(mockOAuthTokenService.generateTokens.called).to.be.false
    expect(mockLogger.info.args).to.deep.include([
      'Device authorization approved',
      { client_id: 'cid', user_id: userId, org_id: orgId },
    ])
    expect(mockLogger.info.args).to.deep.include([
      'Device authorization denied',
      { client_id: 'cid', user_id: userId },
    ])
  })

  it('should surface isDynamic on consent data', async () => {
    sinon.stub(OAuthDeviceCode, 'findOne').resolves({
      status: OAuthDeviceCodeStatus.PENDING,
      expiresAt: new Date(Date.now() + 60_000),
      clientId: 'cid',
      scopes: ['user:read'],
    } as any)
    mockOAuthAppService.getAppByClientId.resolves({
      ...app,
      isDynamic: true,
      description: 'dyn',
    })
    const data = await service.getConsentData('ABCD-EFGH')
    expect(data.app.isDynamic).to.equal(true)
  })

  it('should omit isDynamic when the app is first-party', async () => {
    sinon.stub(OAuthDeviceCode, 'findOne').resolves({
      status: OAuthDeviceCodeStatus.PENDING,
      expiresAt: new Date(Date.now() + 60_000),
      clientId: 'cid',
      scopes: ['user:read'],
    } as any)
    mockOAuthAppService.getAppByClientId.resolves({ ...app, isDynamic: false })
    const data = await service.getConsentData('ABCD-EFGH')
    expect(data.app.isDynamic).to.equal(false)
  })

  it('should normalize hyphenated user_code before lookup', async () => {
    const findOne = sinon.stub(OAuthDeviceCode, 'findOne').resolves({
      status: OAuthDeviceCodeStatus.PENDING,
      expiresAt: new Date(Date.now() + 60_000),
      clientId: 'cid',
      scopes: ['user:read'],
    } as any)
    mockOAuthAppService.getAppByClientId.resolves(app)
    await service.getConsentData('ab-cd-efgh')
    expect(findOne.firstCall.args[0]).to.deep.equal({ userCode: sha256Hex('ABCDEFGH') })
  })

  it('still finds a pending code stored in plain text before codes were hashed', async () => {
    const legacy = {
      status: OAuthDeviceCodeStatus.PENDING,
      expiresAt: new Date(Date.now() + 60_000),
      clientId: 'cid',
      scopes: ['user:read'],
    }
    const findOne = sinon
      .stub(OAuthDeviceCode, 'findOne')
      .callsFake(((query: { userCode: string }) =>
        Promise.resolve(query.userCode === 'ABCDEFGH' ? legacy : null)) as any)
    mockOAuthAppService.getAppByClientId.resolves(app)
    const data = await service.getConsentData('abcd-efgh')
    expect(data.app.name).to.equal('CLI')
    expect(findOne.args.map((a) => a[0])).to.deep.equal([
      { userCode: sha256Hex('ABCDEFGH') },
      { userCode: 'ABCDEFGH' },
    ])
  })

  it('should reject unknown, expired, and already-used user_code', async () => {
    const findOne = sinon.stub(OAuthDeviceCode, 'findOne')
    // An unknown code is looked up twice: hashed, then as a code stored before codes were hashed.
    findOne.onCall(0).resolves(null)
    findOne.onCall(1).resolves(null)
    try {
      await service.getConsentData('ABCD-EFGH')
      expect.fail('should have thrown')
    } catch (err) {
      expect(err).to.be.instanceOf(NotFoundError)
    }

    findOne.onCall(2).resolves({
      status: OAuthDeviceCodeStatus.PENDING,
      expiresAt: new Date(Date.now() - 1000),
    } as any)
    try {
      await service.getConsentData('ABCD-EFGH')
      expect.fail('should have thrown')
    } catch (err) {
      expect(err).to.be.instanceOf(DeviceGrantError)
      expect((err as DeviceGrantError).oauthError).to.equal('expired_token')
    }

    findOne.onCall(3).resolves({
      status: OAuthDeviceCodeStatus.APPROVED,
      expiresAt: new Date(Date.now() + 60_000),
    } as any)
    try {
      await service.getConsentData('ABCD-EFGH')
      expect.fail('should have thrown')
    } catch (err) {
      expect(err).to.be.instanceOf(BadRequestError)
    }
  })

  it('should strip hyphens in normalizeUserCode', () => {
    expect(service.normalizeUserCode('ab-cd-efgh')).to.equal('ABCDEFGH')
    expect(service.normalizeUserCode('ABCD EFGH')).to.equal('ABCDEFGH')
  })
})
