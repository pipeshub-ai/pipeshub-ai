import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { Types } from 'mongoose'
import { FirstPartyDeviceAppService } from '../../../../src/modules/oauth_provider/services/oauth.first_party_device.service'
import {
  OAuthApp,
  OAuthGrantType,
} from '../../../../src/modules/oauth_provider/schema/oauth.app.schema'
import { Org } from '../../../../src/modules/user_management/schema/org.schema'
import { Users } from '../../../../src/modules/user_management/schema/users.schema'
import { FIRST_PARTY_DEVICE_CLIENT_ID } from '../../../../src/modules/oauth_provider/constants/constants'
import { AgentMcpScopes } from '../../../../src/modules/oauth_provider/config/scopes.config'
import { setOAuthAppRepository } from '../../../../src/libs/repositories/oauth-app'
import { setIdentityPort } from '../../../../src/libs/repositories/identity'
import { getCurrentOrgId, system } from '../../../../src/libs/context/orgContext'
import { createMockLogger, createSnakeCaseLogKeyGuard, MockLogger } from '../../../helpers/mock-logger'
import { NO_APP_CREATOR } from '../../../../src/libs/repositories/oauth-app'

describe('FirstPartyDeviceAppService', () => {
  let service: FirstPartyDeviceAppService
  let mockEncryptionService: any
  const orgId = new Types.ObjectId()
  const userId = new Types.ObjectId()
  // Every logger a test builds, for the snake_case check after it.
  const madeLoggers: MockLogger[] = []
  const newLogger = (): MockLogger => {
    const logger = createMockLogger()
    madeLoggers.push(logger)
    return logger
  }
  const snakeCaseKeys = createSnakeCaseLogKeyGuard()
  after(() => snakeCaseKeys.report())

  beforeEach(() => {
    mockEncryptionService = {
      encrypt: sinon.stub().returns('encrypted-secret'),
    }
    service = new FirstPartyDeviceAppService(
      newLogger(),
      mockEncryptionService,
      {
        getAllowedScopeNamesForRole: sinon.stub().returns([...AgentMcpScopes]),
      } as any,
      {
        mcpScopes: [...AgentMcpScopes],
      } as any,
    )
    const orgQuery: any = {
      sort: sinon.stub().returnsThis(),
      select: sinon.stub().returnsThis(),
      lean: sinon.stub().resolves({ _id: orgId }),
    }
    sinon.stub(Org, 'findOne').returns(orgQuery)
    const userQuery: any = {
      sort: sinon.stub().returnsThis(),
      select: sinon.stub().returnsThis(),
      lean: sinon.stub().resolves({ _id: userId }),
    }
    sinon.stub(Users, 'findOne').returns(userQuery)
  })

  afterEach(function () {
    snakeCaseKeys.check(this, ...madeLoggers.splice(0))
    sinon.restore()
    setOAuthAppRepository()
    setIdentityPort()
    delete process.env.DOC_STORE
  })

  // Discovery and the device endpoint have no session, so nothing is bound when this runs.
  for (const store of ['mongo', 'postgres']) {
    it(`runs as the install organisation when nothing is bound (${store})`, async () => {
      process.env.DOC_STORE = store
      setIdentityPort({ oldestOrgId: async () => 'org-1' } as any)
      let bound: string | undefined
      setOAuthAppRepository({
        findByClientId: async () => {
          bound = getCurrentOrgId()
          return { _id: 'a', clientId: FIRST_PARTY_DEVICE_CLIENT_ID, allowedScopes: [...AgentMcpScopes] }
        },
      } as any)

      expect(await service.getOrCreate()).to.equal(FIRST_PARTY_DEVICE_CLIENT_ID)
      expect(bound).to.equal('org-1')
    })
  }

  // Whoever asks first, the app is the instance's: stored where instance clients are, never derived from the caller.
  it('stores the app in the organisation the instance client store names, and reads it back there (PostgreSQL)', async () => {
    process.env.DOC_STORE = 'postgres'
    setIdentityPort({
      oldestOrgId: async () => {
        throw new Error('the instance client store names the organisation')
      },
    } as any)
    const seen: Array<string | undefined> = []
    let stored: Record<string, unknown> | undefined
    setOAuthAppRepository({
      findByClientId: async () => {
        seen.push(getCurrentOrgId())
        return stored ? { _id: 'a', ...stored } : null
      },
      create: async (input: Record<string, unknown>) => {
        seen.push(getCurrentOrgId())
        stored = input
        return input
      },
    } as any)
    service = new FirstPartyDeviceAppService(
      newLogger() as any,
      mockEncryptionService,
      { getAllowedScopeNamesForRole: sinon.stub().returns([...AgentMcpScopes]) } as any,
      { mcpScopes: [...AgentMcpScopes] } as any,
      async () => 'org-1',
    )

    expect(await service.getOrCreate()).to.equal(FIRST_PARTY_DEVICE_CLIENT_ID)
    expect(await service.getOrCreate()).to.equal(FIRST_PARTY_DEVICE_CLIENT_ID)
    expect(stored?.orgId).to.equal('org-1')
    // created once; the second call finds it under the same organisation
    expect(seen).to.deep.equal(['org-1', 'org-1', 'org-1'])
  })

  it('should return the existing client_id without creating another app', async () => {
    sinon.stub(OAuthApp, 'findOne').resolves({
      clientId: FIRST_PARTY_DEVICE_CLIENT_ID,
      allowedScopes: [...AgentMcpScopes],
    } as any)
    const create = sinon.stub(OAuthApp, 'create')
    const update = sinon.stub(OAuthApp, 'updateOne')

    const clientId = await service.getOrCreate()
    expect(clientId).to.equal(FIRST_PARTY_DEVICE_CLIENT_ID)
    expect(create.called).to.be.false
    expect(update.called).to.be.false
  })

  // An upgraded instance already has the app, stored with the preset of the
  // release that created it; device logins only get scopes on that row.
  it('adds preset scopes an existing app was stored without, and removes none', async () => {
    const appId = new Types.ObjectId()
    const oldPreset = AgentMcpScopes.filter((s) => s !== 'kb:write' && s !== 'kb:upload')
    sinon.stub(OAuthApp, 'findOne').resolves({
      _id: appId,
      orgId,
      clientId: FIRST_PARTY_DEVICE_CLIENT_ID,
      allowedScopes: [...oldPreset, 'custom:kept'],
    } as any)
    const update = sinon.stub(OAuthApp, 'updateOne').resolves({} as any)

    await service.getOrCreate()
    expect(update.calledOnce).to.be.true
    expect(update.firstCall.args).to.deep.equal([
      { _id: appId.toString() },
      { $addToSet: { allowedScopes: { $each: ['kb:write', 'kb:upload'] } } },
    ])
  })

  // The store scopes the update to the org of the call, so the top-up binds the org the stored app row names
  // even when it runs with no request org, as at boot.
  it('tops up the scopes as the org the stored app names when no request org is bound', async () => {
    const seen: Array<string | undefined> = []
    setOAuthAppRepository({
      addAllowedScopes: async () => {
        seen.push(getCurrentOrgId())
      },
    } as any)
    const app = {
      _id: new Types.ObjectId().toString(),
      orgId: orgId.toString(),
      clientId: FIRST_PARTY_DEVICE_CLIENT_ID,
      allowedScopes: AgentMcpScopes.filter((s) => s !== 'kb:write'),
    }

    await system('boot', () => (service as any).addNewPresetScopes(app))
    expect(seen).to.deep.equal([orgId.toString()])
  })

  // Refresh tokens are minted only for offline_access: without it every device
  // login ends when its first access token does.
  it('grants offline_access so device logins get a refresh token, on new and existing apps', async () => {
    const withOffline = [...AgentMcpScopes, 'offline_access']
    service = new FirstPartyDeviceAppService(
      newLogger(),
      mockEncryptionService,
      { getAllowedScopeNamesForRole: sinon.stub().returns(withOffline) } as any,
      { mcpScopes: withOffline } as any,
    )
    const findOne = sinon.stub(OAuthApp, 'findOne')
    findOne.onFirstCall().resolves(null)
    const create = sinon.stub(OAuthApp, 'create').resolves({ clientId: FIRST_PARTY_DEVICE_CLIENT_ID } as any)
    await service.getOrCreate()
    expect((create.firstCall.args[0] as Record<string, unknown>).allowedScopes).to.include('offline_access')

    const appId = new Types.ObjectId()
    findOne.onSecondCall().resolves({ _id: appId, orgId, clientId: FIRST_PARTY_DEVICE_CLIENT_ID, allowedScopes: [...AgentMcpScopes] } as any)
    const update = sinon.stub(OAuthApp, 'updateOne').resolves({} as any)
    await service.getOrCreate()
    expect(update.firstCall.args).to.deep.equal([
      { _id: appId.toString() },
      { $addToSet: { allowedScopes: { $each: ['offline_access'] } } },
    ])
  })

  it('does not add a preset scope the instance MCP_SCOPES leaves out', async () => {
    service = new FirstPartyDeviceAppService(
      newLogger(),
      mockEncryptionService,
      { getAllowedScopeNamesForRole: sinon.stub().returns([...AgentMcpScopes]) } as any,
      { mcpScopes: AgentMcpScopes.filter((s) => s !== 'kb:write' && s !== 'kb:upload') } as any,
    )
    sinon.stub(OAuthApp, 'findOne').resolves({
      _id: new Types.ObjectId(),
      clientId: FIRST_PARTY_DEVICE_CLIENT_ID,
      allowedScopes: AgentMcpScopes.filter((s) => s !== 'kb:write' && s !== 'kb:upload'),
    } as any)
    const update = sinon.stub(OAuthApp, 'updateOne')

    await service.getOrCreate()
    expect(update.called).to.be.false
  })

  it('still returns the client_id when the scope update fails', async () => {
    sinon.stub(OAuthApp, 'findOne').resolves({
      _id: new Types.ObjectId(),
      orgId: new Types.ObjectId(),
      clientId: FIRST_PARTY_DEVICE_CLIENT_ID,
      allowedScopes: [],
    } as any)
    const update = sinon.stub(OAuthApp, 'updateOne').rejects(new Error('mongo down'))

    expect(await service.getOrCreate()).to.equal(FIRST_PARTY_DEVICE_CLIENT_ID)
    expect(update.calledOnce, 'the update was attempted').to.be.true
  })

  it('should create a public device-only app with the agent preset', async () => {
    sinon.stub(OAuthApp, 'findOne').resolves(null)
    const create = sinon.stub(OAuthApp, 'create').resolves({
      clientId: FIRST_PARTY_DEVICE_CLIENT_ID,
    } as any)

    const clientId = await service.getOrCreate()
    expect(clientId).to.equal(FIRST_PARTY_DEVICE_CLIENT_ID)
    const data = create.firstCall.args[0] as Record<string, unknown>
    expect(data.clientId).to.equal(FIRST_PARTY_DEVICE_CLIENT_ID)
    expect(data.name).to.equal('PipesHub agent')
    expect(data.isConfidential).to.equal(false)
    expect(data.isDynamic).to.equal(false)
    expect(data.allowedGrantTypes).to.deep.equal([
      OAuthGrantType.DEVICE_CODE,
      OAuthGrantType.REFRESH_TOKEN,
    ])
    expect(data.allowedGrantTypes).to.not.include(
      OAuthGrantType.CLIENT_CREDENTIALS,
    )
    expect(data.allowedScopes).to.deep.equal([...AgentMcpScopes])
    expect(mockEncryptionService.encrypt.calledOnce).to.be.true
    // One app for the whole instance: it belongs to the install organisation and names no person as its creator.
    expect(String(data.orgId)).to.equal(orgId.toString())
    expect(String(data.createdBy)).to.equal(NO_APP_CREATOR)
    expect((Users.findOne as sinon.SinonStub).called).to.be.false
    expect(madeLoggers[0]?.info.args).to.deep.include([
      'First-party device app created',
      { client_id: FIRST_PARTY_DEVICE_CLIENT_ID, org_id: orgId.toString() },
    ])
  })

  it('should return null when the instance has no org', async () => {
    ;(Org.findOne as sinon.SinonStub).returns({
      sort: sinon.stub().returnsThis(),
      select: sinon.stub().returnsThis(),
      lean: sinon.stub().resolves(null),
    })
    sinon.stub(OAuthApp, 'findOne').resolves(null)
    const create = sinon.stub(OAuthApp, 'create')

    expect(await service.getOrCreate()).to.equal(null)
    expect(create.called).to.be.false
  })

  it('does not wait for a user to borrow as the creator', async () => {
    ;(Users.findOne as sinon.SinonStub).returns({
      sort: sinon.stub().returnsThis(),
      select: sinon.stub().returnsThis(),
      lean: sinon.stub().resolves(null),
    })
    sinon.stub(OAuthApp, 'findOne').resolves(null)
    const create = sinon.stub(OAuthApp, 'create').resolves({ clientId: FIRST_PARTY_DEVICE_CLIENT_ID } as any)

    expect(await service.getOrCreate()).to.equal(FIRST_PARTY_DEVICE_CLIENT_ID)
    expect(String((create.firstCall.args[0] as Record<string, unknown>).createdBy)).to.equal(NO_APP_CREATOR)
  })

  it('should return the winner when two creates race on clientId', async () => {
    const findOne = sinon.stub(OAuthApp, 'findOne')
    findOne.onFirstCall().resolves(null)
    findOne.onSecondCall().resolves({
      clientId: FIRST_PARTY_DEVICE_CLIENT_ID,
    } as any)
    sinon.stub(OAuthApp, 'create').rejects(new Error('E11000 duplicate key'))

    expect(await service.getOrCreate()).to.equal(FIRST_PARTY_DEVICE_CLIENT_ID)
  })

  it('should omit scopes that are not in MCP_SCOPES', async () => {
    service = new FirstPartyDeviceAppService(
      newLogger(),
      mockEncryptionService,
      {
        getAllowedScopeNamesForRole: sinon.stub().returns([...AgentMcpScopes]),
      } as any,
      {
        mcpScopes: ['user:read', 'kb:read'],
      } as any,
    )
    sinon.stub(OAuthApp, 'findOne').resolves(null)
    const create = sinon.stub(OAuthApp, 'create').resolves({
      clientId: FIRST_PARTY_DEVICE_CLIENT_ID,
    } as any)

    await service.getOrCreate()
    const data = create.firstCall.args[0] as Record<string, unknown>
    expect(data.allowedScopes).to.deep.equal(['kb:read', 'user:read'])
  })

  it('should return null when the agent preset intersects MCP_SCOPES as empty', async () => {
    service = new FirstPartyDeviceAppService(
      newLogger(),
      mockEncryptionService,
      {
        getAllowedScopeNamesForRole: sinon.stub().returns([...AgentMcpScopes]),
      } as any,
      {
        mcpScopes: ['config:read'],
      } as any,
    )
    sinon.stub(OAuthApp, 'findOne').resolves(null)
    const create = sinon.stub(OAuthApp, 'create')

    expect(await service.getOrCreate()).to.equal(null)
    expect(create.called).to.be.false
  })
})
