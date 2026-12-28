import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import * as connectorUtils from '../../../../src/modules/tokens_manager/utils/connector.utils'
import * as connectorControllers from '../../../../src/modules/tokens_manager/controllers/connector.controllers'
import {
  getOAuthConfigRegistry,
  getOAuthConfigRegistryByType,
  getAllOAuthConfigs,
  createOAuthConfig,
  getOAuthConfig,
  updateOAuthConfig,
  deleteOAuthConfig,
} from '../../../../src/modules/tokens_manager/controllers/oauth.controllers'

describe('tokens_manager/controllers/oauth.controllers', () => {
  let mockAppConfig: any

  beforeEach(() => {
    mockAppConfig = {
      connectorBackend: 'http://connector-backend:8088',
    }
  })

  afterEach(() => {
    sinon.restore()
  })

  describe('getOAuthConfigRegistry', () => {
    it('should return an async handler function', () => {
      const handler = getOAuthConfigRegistry(mockAppConfig)
      expect(handler).to.be.a('function')
    })

    it('should throw UnauthorizedError when userId is missing', async () => {
      const handler = getOAuthConfigRegistry(mockAppConfig)
      const req: any = { user: {}, query: {}, params: {}, headers: {} }
      const res: any = { status: sinon.stub().returnsThis(), json: sinon.stub() }
      const next = sinon.stub()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call executeConnectorCommand for valid request', async () => {
      const handler = getOAuthConfigRegistry(mockAppConfig)
      sinon.stub(connectorControllers, 'isUserAdmin').resolves(false)
      sinon.stub(connectorUtils, 'executeConnectorCommand').resolves({
        statusCode: 200,
        data: { configs: [] },
      })
      sinon.stub(connectorUtils, 'handleConnectorResponse')

      const req: any = {
        user: { userId: 'user-1' },
        query: {},
        params: {},
        headers: {},
      }
      const res: any = { status: sinon.stub().returnsThis(), json: sinon.stub() }
      const next = sinon.stub()

      await handler(req, res, next)

      expect((connectorUtils.executeConnectorCommand as sinon.SinonStub).calledOnce).to.be.true
    })
  })

  describe('getOAuthConfigRegistryByType', () => {
    it('should return an async handler', () => {
      const handler = getOAuthConfigRegistryByType(mockAppConfig)
      expect(handler).to.be.a('function')
    })
  })

  describe('replaceUnreadable on an OAuth app save', () => {
    for (const [name, make, params] of [
      ['create', createOAuthConfig, { connectorType: 'jira' }],
      ['update', updateOAuthConfig, { connectorType: 'jira', configId: 'c1' }],
    ] as const) {
      it(`${name} forwards the flag to the connector service, and only the boolean true`, async () => {
        sinon.stub(connectorControllers, 'isUserAdmin').resolves(true)
        const command = sinon.stub(connectorUtils, 'executeConnectorCommand').resolves({ statusCode: 200, data: {} })
        sinon.stub(connectorUtils, 'handleConnectorResponse')
        const res: any = { status: sinon.stub().returnsThis(), json: sinon.stub() }
        for (const flag of [true, 'true']) {
          const req: any = {
            user: { userId: 'user-1' },
            params,
            query: {},
            headers: {},
            body: { oauthInstanceName: 'App', config: { clientSecret: 's' }, replaceUnreadable: flag },
          }
          await make(mockAppConfig)(req, res, sinon.stub() as never)
        }
        expect(command.firstCall.args[3]).to.deep.include({ replaceUnreadable: true })
        expect(command.secondCall.args[3]).to.not.have.property('replaceUnreadable')
      })
    }
  })

  describe('createOAuthConfig', () => {
    it('should call next with error when connectorType is missing', async () => {
      const handler = createOAuthConfig(mockAppConfig)
      const req: any = {
        user: { userId: 'user-1' },
        params: {},
        body: { oauthInstanceName: 'test', config: {}, baseUrl: 'http://test.com' },
        headers: {},
      }
      const res: any = {}
      const next = sinon.stub()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('answers a 204 from the connectors service with 204, and its audit line does not throw', async () => {
      sinon.stub(connectorUtils, 'executeConnectorCommand').resolves({ statusCode: 204, data: undefined } as never)
      const handler = createOAuthConfig(mockAppConfig)
      const req: any = {
        user: { userId: 'user-1', orgId: 'org-1' },
        params: { connectorType: 'google' },
        body: { oauthInstanceName: 'test', config: {} },
        headers: {},
      }
      const res: any = { status: sinon.stub().returnsThis(), json: sinon.stub(), end: sinon.stub() }
      const next = sinon.stub()

      await handler(req, res, next)

      expect(res.status.calledOnceWithExactly(204)).to.be.true
      expect(res.end.calledOnce).to.be.true
      expect(next.called, 'no error after the 204').to.be.false
    })

    it('should call next with error when oauthInstanceName is missing', async () => {
      const handler = createOAuthConfig(mockAppConfig)
      const req: any = {
        user: { userId: 'user-1' },
        params: { connectorType: 'google' },
        body: { config: {}, baseUrl: 'http://test.com' },
        headers: {},
      }
      const res: any = {}
      const next = sinon.stub()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('getOAuthConfig', () => {
    it('should call next with error when configId is missing', async () => {
      const handler = getOAuthConfig(mockAppConfig)
      const req: any = {
        user: { userId: 'user-1' },
        params: { connectorType: 'google' },
        headers: {},
      }
      const res: any = {}
      const next = sinon.stub()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('updateOAuthConfig', () => {
    it('should call next with error when neither name nor config provided', async () => {
      const handler = updateOAuthConfig(mockAppConfig)
      const req: any = {
        user: { userId: 'user-1' },
        params: { connectorType: 'google', configId: 'cfg-1' },
        body: { baseUrl: 'http://test.com' },
        headers: {},
      }
      const res: any = {}
      const next = sinon.stub()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('deleteOAuthConfig', () => {
    it('should return an async handler', () => {
      const handler = deleteOAuthConfig(mockAppConfig)
      expect(handler).to.be.a('function')
    })

    for (const [query, suffix] of [
      [{ force: 'true' }, '?force=true'],
      [{ force: 'false' }, ''],
      [{}, ''],
    ] as const) {
      it(`passes force on to the connector service only when it is true (${JSON.stringify(query)})`, async () => {
        const execute = sinon.stub(connectorUtils, 'executeConnectorCommand').resolves({ statusCode: 200, data: {} })
        sinon.stub(connectorUtils, 'handleConnectorResponse')
        const req: any = {
          user: { userId: 'user-1' },
          query,
          params: { connectorType: 'Linear', configId: 'app 1' },
          headers: {},
        }
        const next = sinon.stub()

        await deleteOAuthConfig(mockAppConfig)(req, { status: sinon.stub().returnsThis(), json: sinon.stub() } as any, next)

        expect(next.called).to.be.false
        expect(execute.firstCall.args[0]).to.equal(
          `http://connector-backend:8088/api/v1/oauth/Linear/app%201${suffix}`,
        )
      })
    }
  })
})
