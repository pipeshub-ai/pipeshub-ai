import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import nock from 'nock'
import {
  ADMIN,
  Harness,
  call,
  errorMessage,
  fetchConfigToken,
  sessionToken,
  startHarness,
} from './connectors-http-harness'
import * as tokensConfig from '../../../../src/modules/tokens_manager/config/config'
import { createHealthRouter } from '../../../../src/modules/tokens_manager/routes/health.routes'
import { ConfigService } from '../../../../src/modules/tokens_manager/services/cm.service'
import { EntitiesEventProducer, EventType } from '../../../../src/modules/tokens_manager/services/entity_event.service'
import { Logger } from '../../../../src/libs/services/logger.service'
import * as buildInfoUtils from '../../../../src/libs/utils/build-info.utils'
import { captureLogRecords, inRequestContext, newRequestId, recordsOf } from '../../../helpers/log-capture'

/**
 * The legacy Google routes, the health probe, the stored-config fallbacks and the entity-event producer:
 * one line per failure, at its class's level, with no stored body or decrypted value in any line
 * (docs/logging.md, "Connector proxy (Node)").
 */

type Row = Record<string, any>

const GOOGLE = 'https://oauth2.googleapis.com'
const CM_OAUTH_CONFIG = '/api/v1/configurationManager/internal/connectors/googleWorkspaceOauthConfig'
const CM_INDIVIDUAL_CREDENTIALS = '/api/v1/configurationManager/internal/connectors/individual/googleWorkspaceCredentials'
const CM_SECRET_BODY = 'cm-body-marker-4471'
const oauthConfig = { clientId: 'google-client', clientSecret: 'google-secret-do-not-log', enableRealTimeUpdates: true }
const JITTER = 0.123456

const level = (r: Row): string => {
  const l = String(r.level).toLowerCase()
  return l === 'warning' ? 'warn' : l
}

describe('Legacy routes, health probe and stored config: one line per failure', function () {
  this.timeout(30000)
  let records: Row[]
  // The request (or call) under test; a line from any other context is not this test's.
  let requestId: string

  beforeEach(() => {
    records = captureLogRecords()
    requestId = newRequestId('legacy-and-health')
  })
  afterEach(() => sinon.restore())

  const mine = (): Row[] => recordsOf(records, requestId)
  const byMessage = (message: string): Row[] => mine().filter((r) => r.message === message)
  const errors = (): Row[] => mine().filter((r) => level(r) === 'error')
  const ours = (): Record<string, string> => ({ 'x-request-id': requestId })

  describe('legacy Google Workspace routes', () => {
    let h: Harness

    beforeEach(async () => {
      h = await startHarness()
      nock.disableNetConnect()
      nock.enableNetConnect('127.0.0.1')
      // The refresh waits 2^n s plus jitter between Google attempts; only those waits are skipped.
      sinon.stub(Math, 'random').returns(JITTER)
      const realSetTimeout = globalThis.setTimeout
      sinon.stub(globalThis, 'setTimeout').callsFake(((fn: () => void, ms?: number, ...args: unknown[]) =>
        realSetTimeout(fn, typeof ms === 'number' && ms >= 1000 && Math.abs((ms % 1000) - JITTER * 1000) < 1e-6 ? 0 : ms, ...args)) as typeof setTimeout)
    })
    afterEach(async () => {
      nock.cleanAll()
      nock.enableNetConnect()
      await h.close()
    })

    const storedRefreshToken = (): void => {
      h.backend.on('GET', CM_INDIVIDUAL_CREDENTIALS, { status: 200, body: { refresh_token: 'stored-refresh-do-not-log' } })
      h.backend.on('GET', CM_OAUTH_CONFIG, { status: 200, body: oauthConfig })
    }
    const refresh = async (): Promise<number> => {
      records.length = 0
      return (await call(h, 'POST', '/internal/refreshIndividualConnectorToken', fetchConfigToken(h, ADMIN), undefined, ours())).status
    }

    for (const [name, status, body] of [
      ['a dead grant', 400, { error: 'invalid_grant' }],
      ['Google unavailable', 503, { error: 'backendError' }],
    ] as const) {
      it(`${name}: one ERROR line (the middleware's), no line per attempt, 500 as before`, async () => {
        storedRefreshToken()
        const google = nock(GOOGLE).post('/token').reply(status, body).persist()

        expect(await refresh()).to.equal(500)

        // How many POSTs is a behaviour of the route, not of this logging.
        expect(google.isDone()).to.equal(true)
        expect(errors().map((r) => r.message)).to.deep.equal(['http.request.error'])
        expect(mine().filter((r) => String(r.message).startsWith('Error refreshing'))).to.deep.equal([])
        expect(JSON.stringify(records)).to.not.include('stored-refresh-do-not-log')
        expect(JSON.stringify(records)).to.not.include('google-secret-do-not-log')
      })
    }

    it('a refresh that succeeds writes one INFO line of its own', async () => {
      storedRefreshToken()
      h.backend.on('POST', '/api/v1/configurationManager/internal/connectors/googleWorkspaceCredentials', { status: 200, body: { ok: true } })
      nock(GOOGLE).post('/token').reply(200, { access_token: 'fresh-access-do-not-log', expires_in: 3600 })

      expect(await refresh()).to.equal(200)

      expect(mine().filter((r) => ['info', 'warn', 'error'].includes(level(r))).map((r) => r.message)).to.deep.equal([
        'Access token refreshed successfully',
      ])
      expect(JSON.stringify(records)).to.not.include('fresh-access-do-not-log')
    })

    it('the configuration manager failing (5xx) is upstream_5xx at WARN, without its body', async () => {
      h.backend.on('GET', CM_OAUTH_CONFIG, { status: 500, body: { detail: CM_SECRET_BODY, owner: 'ada@acme.test' } })

      const r = await call(h, 'POST', '/getTokenFromCode', sessionToken(h, ADMIN), { tempCode: 'consent-code' }, ours())

      expect(r.status).to.equal(500)
      expect(byMessage('http.request.error').map((x) => [level(x), x.error_class])).to.deep.equal([['warn', 'upstream_5xx']])
      expect(JSON.stringify(records)).to.not.include(CM_SECRET_BODY)
      expect(JSON.stringify(records)).to.not.include('ada@acme.test')
    })

    // 408 too: a 4xx status as the cause would read as `timeout`, an upstream class, and hide our failure at WARN.
    for (const status of [404, 408] as const) {
      it(`the configuration manager refusing (${status}) stays our 500, internal, without its body`, async () => {
        h.backend.on('GET', CM_OAUTH_CONFIG, { status, body: { detail: CM_SECRET_BODY } })

        const r = await call(h, 'POST', '/getTokenFromCode', sessionToken(h, ADMIN), { tempCode: 'consent-code' }, ours())

        expect(r.status).to.equal(500)
        expect(byMessage('http.request.error').map((x) => [level(x), x.error_class])).to.deep.equal([['error', 'internal']])
        expect(JSON.stringify(records)).to.not.include(CM_SECRET_BODY)
      })
    }

    it('the configuration manager answering 502 is upstream_5xx at WARN', async () => {
      h.backend.on('GET', CM_OAUTH_CONFIG, { status: 502, body: { detail: CM_SECRET_BODY } })

      const r = await call(h, 'POST', '/getTokenFromCode', sessionToken(h, ADMIN), { tempCode: 'consent-code' }, ours())

      expect(r.status).to.equal(500)
      expect(byMessage('http.request.error').map((x) => [level(x), x.error_class])).to.deep.equal([['warn', 'upstream_5xx']])
    })

    it('a refresh token missing from storage (a 200 without it) is our 500 and logs nothing of the stored answer', async () => {
      h.backend.on('GET', CM_INDIVIDUAL_CREDENTIALS, { status: 200, body: { topicName: CM_SECRET_BODY } })

      expect(await refresh()).to.equal(500)

      expect(errors().map((r) => [r.message, r.error_class])).to.deep.equal([['http.request.error', 'internal']])
      expect(JSON.stringify(records)).to.not.include(CM_SECRET_BODY)
    })

    for (const route of ['/getTokenFromCode', '/internal/refreshIndividualConnectorToken'] as const) {
      it(`${route}: no client secret configured is our failure, 500 internal at ERROR, and Google is not called`, async () => {
        sinon.stub(tokensConfig, 'loadAppConfig').resolves({ frontendUrl: 'https://app.acme.test/' } as tokensConfig.AppConfig)
        h.backend.on('GET', CM_INDIVIDUAL_CREDENTIALS, { status: 200, body: { refresh_token: 'stored-refresh-do-not-log' } })
        h.backend.on('GET', CM_OAUTH_CONFIG, { status: 200, body: { ...oauthConfig, clientSecret: '' } })
        const google = nock(GOOGLE).post('/token').reply(200, {})

        const token = route === '/getTokenFromCode' ? sessionToken(h, ADMIN) : fetchConfigToken(h, ADMIN)
        const r = await call(h, 'POST', route, token, route === '/getTokenFromCode' ? { tempCode: 'consent-code' } : undefined, ours())

        expect(r.status).to.equal(500)
        expect(errorMessage(r)).to.equal('Google Workspace client id or secret is not configured')
        expect(errors().map((x) => [x.message, x.error_class])).to.deep.equal([['http.request.error', 'internal']])
        expect(google.isDone()).to.equal(false)
      })
    }
  })

  describe('entity-event producer', () => {
    const producerOver = (publish: () => Promise<void>): EntitiesEventProducer =>
      new EntitiesEventProducer(
        { isConnected: () => true, connect: async () => undefined, disconnect: async () => undefined, publish } as any,
        Logger.getInstance({ service: 'tokens_manager' }),
      )
    const event = { eventType: EventType.AppEnabledEvent, timestamp: 1, payload: { orgId: 'o', appGroup: 'g', appGroupId: 'id', apps: [] } } as any

    it('a published event is one DEBUG line with event_type and topic', async () => {
      await inRequestContext(requestId, () => producerOver(async () => undefined).publishEvent(event))

      expect(mine().map((r) => [level(r), r.message, r.metadata?.event_type, r.metadata?.topic])).to.deep.equal([
        ['debug', 'broker.event.published', 'appEnabled', 'entity-events'],
      ])
    })

    it('a failed publish rejects with the broker error and writes no line (the request logs it once)', async () => {
      const failure = new Error('Connection is closed.')
      let raised: unknown
      try {
        await inRequestContext(requestId, () =>
          producerOver(async () => {
            throw failure
          }).publishEvent(event),
        )
      } catch (error) {
        raised = error
      }

      expect(raised).to.equal(failure)
      expect(mine()).to.deep.equal([])
    })
  })

  describe('health probe', () => {
    let deployment: Record<string, string | undefined>
    let readDeploymentConfig: sinon.SinonStub
    let axiosGet: sinon.SinonStub
    type Handler = (req: unknown, res: unknown, next: unknown) => Promise<void>
    let handler: Handler
    let servicesHandler: Handler
    let stores: Record<'RedisService' | 'KafkaService' | 'MongoService' | 'kv', { get: sinon.SinonStub; healthCheck: sinon.SinonStub }>

    beforeEach(() => {
      deployment = { dataStoreType: 'arangodb', messageBrokerType: 'redis', kvStoreType: 'redis', vectorDbType: 'qdrant' }
      readDeploymentConfig = sinon.stub().callsFake(async () => ({ ...deployment }))
      sinon.stub(ConfigService, 'getInstance').returns({ readDeploymentConfig } as any)
      sinon.stub(buildInfoUtils, 'getBuildInfo').returns({ version: '0.0.0', commitId: 'a'.repeat(40) } as any)
      axiosGet = sinon.stub(require('axios'), 'get')
      const store = () => ({ get: sinon.stub().resolves(null), healthCheck: sinon.stub().resolves(true) })
      stores = { RedisService: store(), KafkaService: store(), MongoService: store(), kv: store() }
      const appConfig = {
        aiBackend: 'http://query',
        connectorBackend: 'http://connector',
        indexingBackend: 'http://indexing',
        deployment,
      }
      const container = {
        isBound: () => true,
        get: (key: string) =>
          key === 'AppConfig'
            ? appConfig
            : key === 'AuthMiddleware'
              ? { authenticate: () => undefined }
              : stores[key as keyof typeof stores],
      } as any
      const router = createHealthRouter(container, { get: () => stores.kv } as any) as any
      const handlerOf = (path: string): Handler => {
        const layer = router.stack.find((l: any) => l.route?.path === path && l.route.methods.get)
        return layer.route.stack[layer.route.stack.length - 1].handle
      }
      handler = handlerOf('/')
      servicesHandler = handlerOf('/services')
    })
    afterEach(() => {
      ;(ConfigService as any).instance = undefined
    })

    const answer = (graph: unknown, vector: unknown = { status: 200 }): void => {
      axiosGet.callsFake(async (url: string) => {
        const reply = url.includes('graph-db') ? graph : vector
        if (reply instanceof Error) throw reply
        return reply
      })
    }
    const probe = async (): Promise<sinon.SinonStub> => {
      const next = sinon.stub()
      await inRequestContext(requestId, () =>
        handler({}, { status: sinon.stub().returnsThis(), json: sinon.stub().returnsThis() }, next),
      )
      return next
    }
    const changes = (): Array<[string, string, string, string]> =>
      byMessage('health.check.changed').map((r) => [level(r), r.metadata.check, r.metadata.state, r.metadata.previous])

    it('a check that turns unhealthy is one WARN, then DEBUG while it stays so, then one INFO when it recovers', async () => {
      answer({ status: 500 })
      await probe()
      await probe()
      await probe()
      answer({ status: 200 })
      await probe()

      expect(changes().filter(([, check]) => check === 'graph_db')).to.deep.equal([
        ['warn', 'graph_db', 'unhealthy', 'none'],
        ['debug', 'graph_db', 'unhealthy', 'unhealthy'],
        ['debug', 'graph_db', 'unhealthy', 'unhealthy'],
        ['info', 'graph_db', 'healthy', 'unhealthy'],
      ])
      const first = byMessage('health.check.changed')[0]
      expect([first.status, first.error_class]).to.deep.equal([500, 'upstream_5xx'])
      expect(errors()).to.deep.equal([])
    })

    it('a first probe that finds every check healthy writes nothing above DEBUG', async () => {
      answer({ status: 200 })
      await probe()

      expect(mine().filter((r) => level(r) !== 'debug')).to.deep.equal([])
    })

    it('a timed-out graph check is WARN reason=timeout; a refused connection is WARN state=unknown', async () => {
      answer(Object.assign(new Error('timeout of 5000ms exceeded'), { code: 'ECONNABORTED', request: {} }))
      await probe()
      answer(Object.assign(new Error('connect ECONNREFUSED'), { code: 'ECONNREFUSED' }))
      await probe()

      const graph = byMessage('health.check.changed').filter((r) => r.metadata.check === 'graph_db')
      expect(graph.map((r) => [level(r), r.metadata.state, r.reason, r.error_class])).to.deep.equal([
        ['warn', 'unhealthy', 'timeout', 'timeout'],
        ['warn', 'unknown', 'connector_refused', undefined],
      ])
    })

    it('the vector check is logged the same way', async () => {
      answer({ status: 200 }, { status: 503 })
      await probe()

      expect(changes().filter(([, check]) => check === 'vector_db')).to.deep.equal([['warn', 'vector_db', 'unhealthy', 'none']])
    })

    for (const [check, service, method] of [
      ['redis', 'RedisService', 'get'],
      ['message_broker', 'KafkaService', 'healthCheck'],
      ['mongodb', 'MongoService', 'healthCheck'],
      ['kv_store', 'kv', 'healthCheck'],
    ] as const) {
      it(`${check}: a failed store check is named in one WARN, then one INFO when it recovers`, async () => {
        deployment.kvStoreType = 'etcd'
        answer({ status: 200 })
        stores[service][method].rejects(Object.assign(new Error(`${check} did not answer`), { name: 'TimeoutError' }))
        await probe()
        await probe()
        stores[service][method].resolves(method === 'get' ? null : true)
        await probe()

        const lines = byMessage('health.check.changed').filter((r) => level(r) !== 'debug')
        expect(lines.map((r) => [level(r), r.metadata.check, r.metadata.state, r.reason, r.error_class])).to.deep.equal([
          ['warn', check, 'unhealthy', 'timeout', 'timeout'],
          ['info', check, 'healthy', undefined, undefined],
        ])
      })
    }

    it('a store client that answers false is a WARN reason=check_failed', async () => {
      answer({ status: 200 })
      stores.KafkaService.healthCheck.resolves(false)
      await probe()

      const lines = byMessage('health.check.changed').filter((r) => level(r) !== 'debug')
      expect(lines.map((r) => [level(r), r.metadata.check, r.metadata.state, r.reason])).to.deep.equal([
        ['warn', 'message_broker', 'unhealthy', 'check_failed'],
      ])
    })

    describe('GET /services', () => {
      const HEALTHY = { status: 200, data: { status: 'healthy' } }
      const answerServices = (replies: Record<string, unknown>): void => {
        axiosGet.callsFake(async (url: string) => {
          const host = Object.keys(replies).find((name) => url === `http://${name}/health`)
          const reply = host === undefined ? HEALTHY : replies[host]
          if (reply instanceof Error) throw reply
          return reply
        })
      }
      const probeServices = async (): Promise<any> => {
        const json = sinon.stub().returnsThis()
        await inRequestContext(requestId, () =>
          servicesHandler({}, { status: sinon.stub().returnsThis(), json }, sinon.stub()),
        )
        return json.firstCall.args[0]
      }
      const aboveDebug = (): Row[] => byMessage('health.check.changed').filter((r) => level(r) !== 'debug')
      const refused = (): Error =>
        Object.assign(new Error('connect ECONNREFUSED'), { code: 'ECONNREFUSED', request: {} })

      for (const service of ['query', 'connector'] as const) {
        it(`${service} going down is one WARN that names it, then DEBUG, then one INFO when it is back`, async () => {
          answerServices({})
          await probeServices()
          answerServices({ [service]: refused() })
          expect((await probeServices()).services[service]).to.equal('unhealthy')
          await probeServices()
          answerServices({})
          await probeServices()

          expect(changes().filter(([, check]) => check === service)).to.deep.equal([
            ['debug', service, 'healthy', 'none'],
            ['warn', service, 'unhealthy', 'healthy'],
            ['debug', service, 'unhealthy', 'unhealthy'],
            ['info', service, 'healthy', 'unhealthy'],
          ])
          expect(aboveDebug().map((r) => [r.metadata.check, r.reason, r.error_class])).to.deep.equal([
            [service, 'connection_refused', 'unavailable'],
            [service, undefined, undefined],
          ])
        })
      }

      for (const [name, reply, status, reason, errorClass] of [
        [
          'a timeout',
          Object.assign(new Error('timeout of 8000ms exceeded'), { code: 'ECONNABORTED', request: {} }),
          undefined,
          'timeout',
          'timeout',
        ],
        [
          'a 503',
          Object.assign(new Error('Request failed with status code 503'), {
            response: { status: 503, data: { status: 'fail', error: 'body-marker-7719' } },
          }),
          503,
          undefined,
          'unavailable',
        ],
        ['a 200 that is no health answer', { status: 200, data: 'body-marker-7719' }, 200, 'unexpected_answer', undefined],
      ] as const) {
        it(`${name} from the connector service says why, without its body`, async () => {
          answerServices({ connector: reply })
          await probeServices()

          expect(
            aboveDebug().map((r) => [level(r), r.metadata.check, r.metadata.state, r.status, r.reason, r.error_class]),
          ).to.deep.equal([['warn', 'connector', 'unhealthy', status, reason, errorClass]])
          expect(JSON.stringify(byMessage('health.check.changed'))).to.not.include('body-marker-7719')
        })
      }

      it('a 200 degraded from the connector service counts as up and is DEBUG only', async () => {
        answerServices({ connector: { status: 200, data: { status: 'degraded', components: 'body-marker-7719' } } })
        const body = await probeServices()

        expect([body.status, body.services.connector]).to.deep.equal(['healthy', 'healthy'])
        expect(aboveDebug()).to.deep.equal([])
        expect(JSON.stringify(byMessage('health.check.changed'))).to.not.include('body-marker-7719')
      })

      it('a 200 degraded from the query service says why, without its body', async () => {
        answerServices({ query: { status: 200, data: { status: 'degraded', components: 'body-marker-7719' } } })
        await probeServices()

        expect(
          aboveDebug().map((r) => [level(r), r.metadata.check, r.metadata.state, r.status, r.reason, r.error_class]),
        ).to.deep.equal([['warn', 'query', 'unhealthy', 200, 'degraded', undefined]])
        expect(JSON.stringify(byMessage('health.check.changed'))).to.not.include('body-marker-7719')
      })

      it('a service that does not make the answer unhealthy writes no line', async () => {
        answerServices({ indexing: refused() })
        const body = await probeServices()

        expect(body.status).to.equal('healthy')
        expect(body.services.indexing).to.equal('unhealthy')
        expect(aboveDebug()).to.deep.equal([])
      })
    })

    it('a store type not written yet is DEBUG only', async () => {
      deployment.dataStoreType = undefined
      deployment.vectorDbType = undefined
      answer({ status: 200 })
      await probe()

      expect(mine().filter((r) => level(r) !== 'debug')).to.deep.equal([])
    })

    it('a deployment record that cannot be read answers from the boot config, with one WARN that does not quote it', async () => {
      // Today's reader swallows its own parse errors; this pins what the route logs if one ever reaches it.
      readDeploymentConfig.callsFake(async () => JSON.parse('{"dataStoreType":xYz-deploy-quoted}'))
      answer({ status: 200 })
      await probe()

      const lines = byMessage('Failed to refresh deployment config')
      expect(lines.map(level)).to.deep.equal(['warn'])
      expect(lines[0].metadata.error.name).to.equal('SyntaxError')
      expect(JSON.stringify(records)).to.not.include('xYz-deploy')
    })

    it('an unexpected failure goes to the error middleware, with no line of its own', async () => {
      answer({ status: 200 })
      const failure = new Error('unexpected serialization error')
      const next = sinon.stub()
      await inRequestContext(requestId, () =>
        handler({}, { status: sinon.stub().returnsThis(), json: sinon.stub().throws(failure) }, next),
      )

      expect(next.calledOnceWithExactly(failure)).to.equal(true)
      expect(mine().filter((r) => level(r) !== 'debug')).to.deep.equal([])
    })
  })

  describe('stored configuration', () => {
    const DECRYPTED_MARKER = 'xYz-unique'
    let kv: { get: sinon.SinonStub; set: sinon.SinonStub; compareAndSet: sinon.SinonStub }
    let service: any

    beforeEach(() => {
      kv = { get: sinon.stub(), set: sinon.stub().resolves(), compareAndSet: sinon.stub().resolves(true) }
      service = Object.create(ConfigService.prototype)
      service.keyValueStoreService = kv
      service.encryptionService = { encrypt: (t: string) => t, decrypt: sinon.stub() }
    })

    const failureOf = async (run: () => Promise<unknown>): Promise<any> => {
      try {
        await inRequestContext(requestId, run)
      } catch (error) {
        return error
      }
      return undefined
    }

    it('a value that cannot be decrypted raises and is never replaced by the environment', async () => {
      kv.get.resolves('stored')
      service.encryptionService.decrypt.throws(new Error('Unsupported state or unable to authenticate data'))

      const error = await failureOf(() => service.getEncryptedConfig('/services/kafka', { brokers: ['env'] }))

      expect(error).to.be.instanceOf(Error)
      expect(kv.set.called).to.equal(false)
      expect(byMessage('Stored config unreadable; using the environment defaults')).to.have.length(0)
    })

    it('a decrypted value that is not JSON is CONFIG_UNREADABLE and is never quoted (JSON.parse quotes it in its message)', async () => {
      kv.get.resolves('stored')
      service.encryptionService.decrypt.returns(`{"uri":${DECRYPTED_MARKER}-42}`)

      const error = await failureOf(() => service.getEncryptedConfig('/services/kafka', {}))

      expect(error?.code).to.equal('CONFIG_UNREADABLE')
      expect(String(error?.message)).to.not.include(DECRYPTED_MARKER)
      expect(kv.set.called).to.equal(false)
      expect(JSON.stringify(records)).to.not.include(DECRYPTED_MARKER)
    })

    it('an unreadable deployment record raises, is not rewritten, and is not quoted', async () => {
      kv.get.resolves(`{"dataStoreType":${DECRYPTED_MARKER}}`)

      const error = await failureOf(() => service.getDeploymentConfig())

      expect(error?.code).to.equal('CONFIG_UNREADABLE')
      expect(kv.set.called || kv.compareAndSet.called).to.equal(false)
      expect(JSON.stringify(records)).to.not.include(DECRYPTED_MARKER)
    })
  })
})
