import 'reflect-metadata'
import { JOURNAL_DETAIL, recordJournalCapability } from '../../../../src/modules/agent-harness/config'
import { envGuard } from '../../../helpers/env-guard'
import { captureLogRecords, inRequestContext, LogRecord, newRequestId, recordsOf } from '../../../helpers/log-capture'
import { expect } from 'chai'
import sinon from 'sinon'
import { ConfigService } from '../../../../src/modules/tokens_manager/services/cm.service'
import { platformAdminCheck } from '../../../../src/config'
import {
  createHealthRouter,
  healthAudience,
  publicHealth,
  publicServicesHealth,
  watchServiceOutages,
} from '../../../../src/modules/tokens_manager/routes/health.routes'
import {
  addServiceHealthCheck,
  clearServiceHealthChecks,
} from '../../../../src/modules/agent-harness/ops/service-health-checks'
import * as buildInfoUtils from '../../../../src/libs/utils/build-info.utils'
import { setStorageReplicaProblemReader } from '../../../../src/modules/storage/utils/replicas'
import { currentOrgContext, makeOrgContext, runWithOrgContext } from '../../../../src/libs/context/orgContext'
import { updateChecker } from '../../../../src/libs/utils/update-check.utils'
import * as updateHelper from '../../../../src/libs/utils/update-helper.utils'
import { requireSessionAuth } from '../../../../src/libs/middlewares/require-session-auth.middleware'
import { BadRequestError, ConflictError } from '../../../../src/libs/errors/http.errors'

const NODE_BUILD = { version: '0.9.1', commitId: 'a'.repeat(40) }

describe('tokens_manager/routes/health.routes', () => {
  let mockRedis: any
  let mockKafka: any
  let mockMongo: any
  let mockKV: any
  let mockAppConfig: any
  let mockAuthMiddleware: any
  let container: any
  let cmContainer: any
  let router: any
  let mockConfigService: any
  let savedRedisMode: string | undefined
  let savedKvStoreType: string | undefined
  let savedMessageBroker: string | undefined

  beforeEach(() => {
    // Default cases assert standalone labels. The cluster integration job
    // runs the whole suite with REDIS_MODE=cluster, which would otherwise
    // change serviceNames.redis to "Redis (Cluster)".
    savedRedisMode = process.env.REDIS_MODE
    delete process.env.REDIS_MODE
    // With both set to postgres an unset REDIS_MODE means the PostgreSQL cache.
    savedKvStoreType = process.env.KV_STORE_TYPE
    savedMessageBroker = process.env.MESSAGE_BROKER
    delete process.env.KV_STORE_TYPE
    delete process.env.MESSAGE_BROKER

    mockConfigService = {
      readDeploymentConfig: sinon.stub().callsFake(() => Promise.resolve({ ...mockAppConfig.deployment })),
    }
    sinon.stub(ConfigService, 'getInstance').returns(mockConfigService as any)
    sinon.stub(buildInfoUtils, 'getBuildInfo').returns(NODE_BUILD)

    mockRedis = { get: sinon.stub().resolves(null) }
    mockKafka = { healthCheck: sinon.stub().resolves(true) }
    mockMongo = { healthCheck: sinon.stub().resolves(true) }
    mockKV = { healthCheck: sinon.stub().resolves(true) }
    mockAppConfig = {
      aiBackend: 'http://localhost:8000',
      connectorBackend: 'http://localhost:8088',
      indexingBackend: 'http://localhost:8091',
      qdrant: { host: 'localhost', port: 6333 },
      arango: { url: 'http://localhost:8529' },
      deployment: {
        dataStoreType: 'arangodb',
        messageBrokerType: 'kafka',
        kvStoreType: 'etcd',
        vectorDbType: 'qdrant',
      },
    }

    mockAuthMiddleware = { authenticate: sinon.stub().callsFake((_req: any, _res: any, next: any) => next()) }

    container = {
      isBound: sinon.stub().returns(true),
      get: sinon.stub().callsFake((key: string) => {
        if (key === 'AuthMiddleware') return mockAuthMiddleware
        if (key === 'RedisService') return mockRedis
        if (key === 'KafkaService') return mockKafka
        if (key === 'MongoService') return mockMongo
        if (key === 'AppConfig') return mockAppConfig
      }),
    }

    cmContainer = {
      get: sinon.stub().returns(mockKV),
    }

    router = createHealthRouter(container, cmContainer)
  })

  afterEach(() => {
    (ConfigService as any).instance = undefined
    sinon.restore()
    for (const [name, saved] of [
      ['REDIS_MODE', savedRedisMode],
      ['KV_STORE_TYPE', savedKvStoreType],
      ['MESSAGE_BROKER', savedMessageBroker],
    ] as const) {
      if (saved === undefined) delete process.env[name]
      else process.env[name] = saved
    }
  })

  function findHandler(path: string, method: string) {
    const layer = router.stack.find(
      (l: any) => l.route && l.route.path === path && l.route.methods[method],
    )
    if (!layer) return null
    return layer.route.stack[layer.route.stack.length - 1].handle
  }

  // The handlers' own cases read the admin's report; the public answer has its own block (R41OPS-FU-8).
  function mockRes(detail = true) {
    const res: any = {
      status: sinon.stub().returnsThis(),
      json: sinon.stub().returnsThis(),
      locals: { healthDetail: detail },
    }
    return res
  }

  describe('createHealthRouter', () => {
    it('should create a router with health check routes', () => {
      expect(router).to.exist

      const routes = (router as any).stack.filter((r: any) => r.route)
      const paths = routes.map((r: any) => r.route.path)

      expect(paths).to.include('/')
      expect(paths).to.include('/services')
    })
  })

  describe('GET / - health check', () => {
    it('reports PostgreSQL in place of MongoDB when the document store is PostgreSQL', async () => {
      container.isBound.callsFake((key: string) => key !== 'MongoService')
      router = createHealthRouter(container, cmContainer)
      const boot = require('../../../../src/libs/db/boot')
      const uow = require('../../../../src/libs/db/uow')
      const epoch = sinon.stub(boot, 'readStoreEpoch').resolves(1)
      sinon.stub(uow, 'pgRuntime').returns({})
      sinon.stub(require('axios'), 'get').resolves({ status: 200, data: { status: 'healthy' } })

      const res = mockRes()
      await findHandler('/', 'get')({}, res, sinon.stub())
      let body = res.json.firstCall.args[0]
      expect(body.services).to.not.have.property('mongodb')
      expect(body.serviceNames).to.not.have.property('mongodb')
      expect(body.services.postgres).to.equal('healthy')
      expect(body.serviceNames.postgres).to.equal('PostgreSQL')
      expect(body.status).to.equal('healthy')

      epoch.rejects(new Error('down'))
      const res2 = mockRes()
      await findHandler('/', 'get')({}, res2, sinon.stub())
      body = res2.json.firstCall.args[0]
      expect(body.services.postgres).to.equal('unhealthy')
      expect(body.status).to.equal('unhealthy')
    })

    it('should return healthy status when all services are healthy', async () => {
      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      // Stub axios for graph DB and vector DB health checks
      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').resolves({ status: 200 })

      await handler({}, res, next)

      expect(res.status.calledWith(200)).to.be.true
      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('healthy')
      expect(jsonArg.services.redis).to.equal('healthy')
      expect(jsonArg.services.messageBroker).to.equal('healthy')
      expect(jsonArg.services.mongodb).to.equal('healthy')
      expect(jsonArg.services.KVStoreservice).to.equal('healthy')
      expect(jsonArg.timestamp).to.be.a('string')
    })

    it('OPS1-2-5: reports the agent harness unavailable with its reason, and stays healthy', async () => {
      const handler = findHandler('/', 'get')
      const res = mockRes()
      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').resolves({ status: 200 })
      recordJournalCapability({ durable: false, reason: 'preparation_failed' })
      const flags = envGuard()
      flags.snapshot()
      try {
        process.env.REPLICA_SET_AVAILABLE = 'true'
        process.env.AGENT_HARNESS_RELAY_ENABLED = 'true'
        process.env.AGENT_HARNESS_WORKER_ENABLED = 'true'
        await handler({}, res, sinon.stub())
      } finally {
        flags.restore()
        recordJournalCapability(null)
      }
      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.agentHarness).to.deep.equal({
        status: 'unavailable',
        reason: 'preparation_failed',
        detail: JOURNAL_DETAIL.preparation_failed,
      })
      expect(jsonArg.status).to.equal('healthy')
    })

    describe('local blob storage with several app replicas', () => {
      let savedReplicas: string | undefined
      beforeEach(() => { savedReplicas = process.env.PIPESHUB_APP_MAX_REPLICAS })
      afterEach(() => {
        if (savedReplicas === undefined) delete process.env.PIPESHUB_APP_MAX_REPLICAS
        else process.env.PIPESHUB_APP_MAX_REPLICAS = savedReplicas
      })

      const run = async (storageConfig: string | null) => {
        mockKV.get = sinon.stub().resolves(storageConfig)
        sinon.stub(require('axios'), 'get').resolves({ status: 200 })
        const res = mockRes()
        await findHandler('/', 'get')({}, res, sinon.stub())
        return res.json.firstCall.args[0]
      }

      it('warns (but stays healthy) when local storage runs on several replicas', async () => {
        process.env.PIPESHUB_APP_MAX_REPLICAS = '6'
        const body = await run(JSON.stringify({ storageType: 'local' }))
        expect(body.status).to.equal('healthy')
        expect(body.warnings).to.have.length(1)
        expect(body.warnings[0]).to.contain('up to 6 app replicas')
      })

      it('warns for the default (no storage configured yet means local)', async () => {
        process.env.PIPESHUB_APP_MAX_REPLICAS = '2'
        const body = await run(null)
        expect(body.warnings).to.have.length(1)
      })

      it('answers without the warning when the storage configuration read stalls', async () => {
        process.env.PIPESHUB_APP_MAX_REPLICAS = '6'
        const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
        try {
          mockKV.get = sinon.stub().returns(new Promise(() => undefined))
          sinon.stub(require('axios'), 'get').resolves({ status: 200 })
          const res = mockRes()
          const answered = findHandler('/', 'get')({}, res, sinon.stub())
          await clock.tickAsync(2000)
          await answered
          const body = res.json.firstCall.args[0]
          expect(body.status).to.equal('healthy')
          expect(body.warnings).to.equal(undefined)
        } finally {
          clock.restore()
        }
      })

      it('reads the storage settings through the replica reader a boot hook sets', async () => {
        process.env.PIPESHUB_APP_MAX_REPLICAS = '6'
        setStorageReplicaProblemReader(async () => null)
        try {
          // the default reader would warn: no setting saved under /services/storage
          expect((await run(null)).warnings).to.equal(undefined)
        } finally {
          setStorageReplicaProblemReader()
        }
      })

      it('does not warn for S3 or for a single replica', async () => {
        process.env.PIPESHUB_APP_MAX_REPLICAS = '6'
        expect((await run(JSON.stringify({ storageType: 's3' }))).warnings).to.equal(undefined)
        sinon.restore()
        sinon.stub(ConfigService, 'getInstance').returns(mockConfigService as any)
        process.env.PIPESHUB_APP_MAX_REPLICAS = '1'
        expect((await run(JSON.stringify({ storageType: 'local' }))).warnings).to.equal(undefined)
      })
    })

    describe('weight-precision warning', () => {
      const PRECISION_KEY = '/services/vectordb/precision_verdict'
      let savedReplicas: string | undefined
      beforeEach(() => {
        savedReplicas = process.env.PIPESHUB_APP_MAX_REPLICAS
        process.env.PIPESHUB_APP_MAX_REPLICAS = '1'
      })
      afterEach(() => {
        if (savedReplicas === undefined) delete process.env.PIPESHUB_APP_MAX_REPLICAS
        else process.env.PIPESHUB_APP_MAX_REPLICAS = savedReplicas
      })

      it('warns, naming the setting to restore, while indexing waits for the precision to match', async () => {
        mockKV.get = sinon.stub().callsFake(async (key: string) =>
          key === PRECISION_KEY ? { mismatch: true, holds: ['fp32'] } : null)
        sinon.stub(require('axios'), 'get').resolves({ status: 200 })
        const res = mockRes()
        await findHandler('/', 'get')({}, res, sinon.stub())
        const body = res.json.firstCall.args[0]
        expect(body.status).to.equal('healthy')
        expect(body.warnings).to.have.length(1)
        expect(body.warnings[0]).to.contain('EMBEDDING_SERVER_PRECISION=fp32')
      })

      it('answers without the warning when the precision read stalls', async () => {
        const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
        try {
          mockKV.get = sinon.stub().callsFake((key: string) =>
            key === PRECISION_KEY ? new Promise(() => undefined) : Promise.resolve(null))
          sinon.stub(require('axios'), 'get').resolves({ status: 200 })
          const res = mockRes()
          const answered = findHandler('/', 'get')({}, res, sinon.stub())
          await clock.tickAsync(2000)
          await answered
          const body = res.json.firstCall.args[0]
          expect(body.status).to.equal('healthy')
          expect(body.warnings).to.equal(undefined)
        } finally {
          clock.restore()
        }
      })

      describe('an unreadable source in the log', () => {
        const UNREADABLE_LINE = 'Could not read a health warning source'
        // An encrypted value (iv:ciphertext:tag) where the plain verdict belongs: JSON.parse rejects it.
        const unreadable = '0'.repeat(24) + ':ab:' + '0'.repeat(32)
        let records: LogRecord[]
        beforeEach(() => {
          records = captureLogRecords()
          sinon.stub(require('axios'), 'get').resolves({ status: 200 })
        })

        /** The level of each unreadable-source line this request wrote, with its source. */
        const linesOf = (requestId: string) =>
          recordsOf(records, requestId)
            .filter((r) => r.message === UNREADABLE_LINE)
            .map((r) => `${r.level}:${r.metadata?.source ?? r.source}`)

        it('warns once per unreadable source, then at debug until it reads again', async () => {
          let stored: unknown = unreadable
          mockKV.get = sinon.stub().callsFake(async (key: string) => (key === PRECISION_KEY ? stored : null))
          const call = async () => {
            const id = newRequestId('health')
            const res = mockRes()
            await inRequestContext(id, () => findHandler('/', 'get')({}, res, sinon.stub()))
            expect(res.status.firstCall.args[0]).to.equal(200)
            expect(res.json.firstCall.args[0].status).to.equal('healthy')
            expect(res.json.firstCall.args[0].warnings).to.equal(undefined)
            return linesOf(id)
          }

          expect(await call()).to.deep.equal(['warning:the weight-precision state'])
          expect(await call()).to.deep.equal(['debug:the weight-precision state'])
          stored = { mismatch: false }
          expect(await call()).to.deep.equal([])
          stored = unreadable
          expect(await call()).to.deep.equal(['warning:the weight-precision state'])
        })

        it('does not count a stalled read as a recovery', async () => {
          let stall = false
          mockKV.get = sinon.stub().callsFake((key: string) => {
            if (key !== PRECISION_KEY) return Promise.resolve(null)
            return stall ? new Promise(() => undefined) : Promise.resolve(unreadable)
          })
          const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
          try {
            const call = async () => {
              const id = newRequestId('health')
              const res = mockRes()
              const answered = inRequestContext(id, () => findHandler('/', 'get')({}, res, sinon.stub()))
              await clock.tickAsync(2000)
              await answered
              expect(res.json.firstCall.args[0].warnings).to.equal(undefined)
              return linesOf(id)
            }

            expect(await call()).to.deep.equal(['warning:the weight-precision state'])
            stall = true
            expect(await call()).to.deep.equal([])
            stall = false
            expect(await call()).to.deep.equal(['debug:the weight-precision state'])
          } finally {
            clock.restore()
          }
        })
      })
    })

    it('should include deployment info in response', async () => {
      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').resolves({ status: 200 })

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.deployment).to.exist
      expect(jsonArg.deployment.kvStoreType).to.equal('etcd')
      expect(jsonArg.deployment.messageBrokerType).to.equal('kafka')
      expect(jsonArg.deployment.graphDbType).to.equal('arangodb')
    })

    it('should include serviceNames in response', async () => {
      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').resolves({ status: 200 })

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.serviceNames).to.exist
      expect(jsonArg.serviceNames.redis).to.equal('Redis')
      expect(jsonArg.serviceNames.mongodb).to.equal('MongoDB')
      expect(jsonArg.serviceNames.messageBroker).to.equal('Kafka')
      expect(jsonArg.serviceNames.graphDb).to.equal('ArangoDB')
      expect(jsonArg.deployment.redisMode).to.equal('standalone')
    })

    it('should show Redis (Cluster) in serviceNames when REDIS_MODE is cluster', async () => {
      process.env.REDIS_MODE = 'cluster'
      router = createHealthRouter(container, cmContainer)

      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').resolves({ status: 200 })

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.serviceNames.redis).to.equal('Redis (Cluster)')
      expect(jsonArg.deployment.redisMode).to.equal('cluster')
    })

    it('names the PostgreSQL queue and the PostgreSQL cache when no Redis or Kafka is used', async () => {
      process.env.REDIS_MODE = 'postgres'
      mockAppConfig.deployment.messageBrokerType = 'postgres'
      router = createHealthRouter(container, cmContainer)

      const res = mockRes()
      sinon.stub(require('axios'), 'get').resolves({ status: 200 })

      await findHandler('/', 'get')({}, res, sinon.stub())

      const names = res.json.firstCall.args[0].serviceNames
      expect(names.messageBroker).to.equal('PostgreSQL queue')
      expect(names.redis).to.equal('PostgreSQL cache')
    })

    it('publishes the postgres cache mode when REDIS_MODE is unset and the KV store and broker are PostgreSQL', async () => {
      process.env.KV_STORE_TYPE = 'postgres'
      process.env.MESSAGE_BROKER = 'postgres'
      mockAppConfig.deployment.messageBrokerType = 'postgres'
      router = createHealthRouter(container, cmContainer)

      const res = mockRes()
      sinon.stub(require('axios'), 'get').resolves({ status: 200 })

      await findHandler('/', 'get')({}, res, sinon.stub())

      const body = res.json.firstCall.args[0]
      expect(body.serviceNames.redis).to.equal('PostgreSQL cache')
      expect(body.deployment.redisMode).to.equal('postgres')
    })

    it('keeps an explicit REDIS_MODE=standalone on Redis when the KV store and broker are PostgreSQL', async () => {
      process.env.REDIS_MODE = 'standalone'
      process.env.KV_STORE_TYPE = 'postgres'
      process.env.MESSAGE_BROKER = 'postgres'
      router = createHealthRouter(container, cmContainer)

      const res = mockRes()
      sinon.stub(require('axios'), 'get').resolves({ status: 200 })

      await findHandler('/', 'get')({}, res, sinon.stub())

      const body = res.json.firstCall.args[0]
      expect(body.serviceNames.redis).to.equal('Redis')
      expect(body.deployment.redisMode).to.equal('standalone')
    })

    it('names the in-process cache when REDIS_MODE is inprocess', async () => {
      process.env.REDIS_MODE = 'inprocess'
      router = createHealthRouter(container, cmContainer)

      const res = mockRes()
      sinon.stub(require('axios'), 'get').resolves({ status: 200 })

      await findHandler('/', 'get')({}, res, sinon.stub())

      expect(res.json.firstCall.args[0].serviceNames.redis).to.equal('In-process cache')
    })

    it('should show Redis (MemoryDB) in serviceNames when REDIS_MODE is memorydb', async () => {
      process.env.REDIS_MODE = 'memorydb'
      router = createHealthRouter(container, cmContainer)

      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').resolves({ status: 200 })

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.serviceNames.redis).to.equal('Redis (MemoryDB)')
      expect(jsonArg.deployment.redisMode).to.equal('memorydb')
    })

    it('should show Neo4j in serviceNames when dataStoreType is neo4j', async () => {
      mockAppConfig.deployment.dataStoreType = 'neo4j'
      router = createHealthRouter(container, cmContainer)

      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').resolves({ status: 200 })

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.serviceNames.graphDb).to.equal('Neo4j')
      expect(jsonArg.deployment.graphDbType).to.equal('neo4j')
    })

    it('labels PostgreSQL and probes it through the connector service', async () => {
      mockAppConfig.deployment.dataStoreType = 'postgres'
      router = createHealthRouter(container, cmContainer)

      const res = mockRes()
      const get = sinon.stub(require('axios'), 'get').resolves({ status: 200 })

      await findHandler('/', 'get')({}, res, sinon.stub())

      const body = res.json.firstCall.args[0]
      expect(body.serviceNames.graphDb).to.equal('PostgreSQL')
      expect(body.services.graphDb).to.equal('healthy')
      expect(get.args.map((a: any[]) => a[0])).to.include('http://localhost:8088/health/graph-db')
    })

    it('reports an unhealthy PostgreSQL graph when the connector probe answers 503', async () => {
      mockAppConfig.deployment.dataStoreType = 'postgres'
      router = createHealthRouter(container, cmContainer)

      const res = mockRes()
      sinon.stub(require('axios'), 'get').callsFake(async (url: string) => ({ status: url.includes('/health/graph-db') ? 503 : 200 }))

      await findHandler('/', 'get')({}, res, sinon.stub())

      const body = res.json.firstCall.args[0]
      expect(body.services.graphDb).to.equal('unhealthy')
      expect(body.status).to.equal('unhealthy')
    })

    it('should show Redis Streams in serviceNames when messageBrokerType is redis', async () => {
      mockAppConfig.deployment.messageBrokerType = 'redis'
      router = createHealthRouter(container, cmContainer)

      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').resolves({ status: 200 })

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.serviceNames.messageBroker).to.equal('Redis Streams')
    })

    it('should not include KVStoreservice when kvStoreType is redis', async () => {
      mockAppConfig.deployment.kvStoreType = 'redis'
      router = createHealthRouter(container, cmContainer)

      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').resolves({ status: 200 })

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.services.KVStoreservice).to.be.undefined
    })

    it('should mark redis as unhealthy when redis throws', async () => {
      mockRedis.get.rejects(new Error('Redis connection failed'))
      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').resolves({ status: 200 })

      await handler({}, res, next)

      expect(res.status.calledWith(200)).to.be.true
      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('unhealthy')
      expect(jsonArg.services.redis).to.equal('unhealthy')
    })

    it('should mark kafka as unhealthy when kafka healthCheck throws', async () => {
      mockKafka.healthCheck.rejects(new Error('Kafka down'))
      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').resolves({ status: 200 })

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('unhealthy')
      expect(jsonArg.services.messageBroker).to.equal('unhealthy')
    })

    it('marks the message broker unhealthy when its healthCheck answers false', async () => {
      mockKafka.healthCheck.resolves(false)
      sinon.stub(require('axios'), 'get').resolves({ status: 200 })
      const res = mockRes()

      await findHandler('/', 'get')({}, res, sinon.stub())

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('unhealthy')
      expect(jsonArg.services.messageBroker).to.equal('unhealthy')
    })

    it('answers within 5s, Redis unhealthy, when every Redis call hangs', async () => {
      const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
      try {
        const never = () => new Promise(() => undefined)
        mockAppConfig.deployment.kvStoreType = 'redis'
        mockAppConfig.deployment.messageBrokerType = 'redis'
        mockConfigService.readDeploymentConfig = sinon.stub().callsFake(never)
        mockRedis.get = sinon.stub().callsFake(never)
        mockKafka.healthCheck = sinon.stub().callsFake(never)
        mockKV.get = sinon.stub().callsFake(never)
        sinon.stub(require('axios'), 'get').resolves({ status: 200 })
        const res = mockRes()

        void findHandler('/', 'get')({}, res, sinon.stub())
        await clock.tickAsync(5000)

        expect(res.json.called, 'no answer within 5s').to.equal(true)
        expect(res.status.calledWith(200)).to.equal(true)
        const jsonArg = res.json.firstCall.args[0]
        expect(jsonArg.status).to.equal('unhealthy')
        expect(jsonArg.services.redis).to.equal('unhealthy')
        expect(jsonArg.services.messageBroker).to.equal('unhealthy')
      } finally {
        clock.restore()
      }
    })

    it('marks mongodb unhealthy when its healthCheck hangs', async () => {
      const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
      try {
        mockMongo.healthCheck = sinon.stub().returns(new Promise(() => undefined))
        sinon.stub(require('axios'), 'get').resolves({ status: 200 })
        const res = mockRes()

        void findHandler('/', 'get')({}, res, sinon.stub())
        await clock.tickAsync(5000)

        expect(res.json.called, 'no answer within 5s').to.equal(true)
        const jsonArg = res.json.firstCall.args[0]
        expect(jsonArg.status).to.equal('unhealthy')
        expect(jsonArg.services.mongodb).to.equal('unhealthy')
        expect(jsonArg.services.redis).to.equal('healthy')
      } finally {
        clock.restore()
      }
    })

    it('answers within 5s when a slow deployment read is followed by a stalled graph probe', async () => {
      const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'performance'] })
      try {
        mockAppConfig.deployment.kvStoreType = 'redis'
        mockConfigService.readDeploymentConfig = sinon.stub().callsFake(
          () => new Promise((resolve) => setTimeout(() => resolve({ ...mockAppConfig.deployment }), 1900)),
        )
        // Behaves as axios does: no answer, then a timeout error once `timeout` ms pass.
        sinon.stub(require('axios'), 'get').callsFake((url: any, opts: any) =>
          String(url).endsWith('/health/graph-db')
            ? new Promise((_resolve, reject) =>
                setTimeout(
                  () => reject(Object.assign(new Error('timeout'), { code: 'ECONNABORTED' })),
                  opts.timeout,
                ))
            : Promise.resolve({ status: 200 }))
        const res = mockRes()

        void findHandler('/', 'get')({}, res, sinon.stub())
        await clock.tickAsync(5000)

        expect(res.json.called, 'no answer within 5s').to.equal(true)
        const jsonArg = res.json.firstCall.args[0]
        expect(jsonArg.status).to.equal('unhealthy')
        expect(jsonArg.services.graphDb).to.equal('unhealthy')
        expect(jsonArg.services.vectorDb).to.equal('healthy')
      } finally {
        clock.restore()
      }
    })

    it('should mark mongodb as unhealthy when mongo healthCheck returns false', async () => {
      mockMongo.healthCheck.resolves(false)
      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').resolves({ status: 200 })

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('unhealthy')
      expect(jsonArg.services.mongodb).to.equal('unhealthy')
    })

    it('should mark mongodb as unhealthy when mongo healthCheck throws', async () => {
      mockMongo.healthCheck.rejects(new Error('Mongo down'))
      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').resolves({ status: 200 })

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('unhealthy')
      expect(jsonArg.services.mongodb).to.equal('unhealthy')
    })

    it('should mark KVStoreservice as unhealthy when kv healthCheck returns false', async () => {
      mockKV.healthCheck.resolves(false)
      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').resolves({ status: 200 })

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('unhealthy')
      expect(jsonArg.services.KVStoreservice).to.equal('unhealthy')
    })

    it('should mark KVStoreservice as unhealthy when kv healthCheck throws', async () => {
      mockKV.healthCheck.rejects(new Error('KV down'))
      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').resolves({ status: 200 })

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('unhealthy')
      expect(jsonArg.services.KVStoreservice).to.equal('unhealthy')
    })

    it('should use fresh deployment config from ConfigService when available', async () => {
      mockConfigService.readDeploymentConfig.resolves({
        dataStoreType: 'neo4j',
        messageBrokerType: 'redis',
        kvStoreType: 'redis',
        vectorDbType: 'qdrant',
      })

      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').resolves({ status: 200 })

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.deployment.graphDbType).to.equal('neo4j')
      expect(jsonArg.deployment.messageBrokerType).to.equal('redis')
      expect(jsonArg.serviceNames.graphDb).to.equal('Neo4j')
      expect(jsonArg.serviceNames.messageBroker).to.equal('Redis Streams')
      expect(jsonArg.services.KVStoreservice).to.be.undefined
    })

    it('should fall back to appConfig for Node-owned fields, and report graph and vector unknown, when readDeploymentConfig fails', async () => {
      mockConfigService.readDeploymentConfig.rejects(new Error('etcd unavailable'))

      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').resolves({ status: 200 })

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.deployment.kvStoreType).to.equal('etcd')
      expect(jsonArg.deployment.messageBrokerType).to.equal('kafka')
      expect(jsonArg.deployment.graphDbType).to.equal('pending')
      // A failed read is not "not written yet": the stores were never probed.
      expect(jsonArg.services.graphDb).to.equal('unknown')
      expect(jsonArg.services.vectorDb).to.equal('unknown')
      expect(jsonArg.status).to.equal('unhealthy')
      expect(jsonArg.serviceNames.graphDb).to.equal('Neo4j')
    })

    it('reports graph and vector unknown, and unhealthy, when the deployment read never answers', async () => {
      const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'performance'] })
      try {
        mockConfigService.readDeploymentConfig = sinon.stub().returns(new Promise(() => undefined))
        const axiosGet = sinon.stub(require('axios'), 'get').resolves({ status: 200 })
        const res = mockRes()

        void findHandler('/', 'get')({}, res, sinon.stub())
        await clock.tickAsync(5000)

        expect(res.json.called, 'no answer within 5s').to.equal(true)
        const jsonArg = res.json.firstCall.args[0]
        expect(jsonArg.services.graphDb).to.equal('unknown')
        expect(jsonArg.services.vectorDb).to.equal('unknown')
        expect(jsonArg.status).to.equal('unhealthy')
        expect(axiosGet.called).to.equal(false)
      } finally {
        clock.restore()
      }
    })

    it('should show graphDb as pending when readDeploymentConfig returns empty object', async () => {
      mockConfigService.readDeploymentConfig.resolves({})

      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').resolves({ status: 200 })

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.deployment.kvStoreType).to.equal('etcd')
      expect(jsonArg.deployment.messageBrokerType).to.equal('kafka')
      expect(jsonArg.deployment.graphDbType).to.equal('pending')
      expect(jsonArg.services.graphDb).to.equal('pending')
      expect(jsonArg.services.vectorDb).to.equal('pending')
      expect(jsonArg.status).to.equal('healthy')
      expect(jsonArg.serviceNames.graphDb).to.equal('Neo4j')
    })

    it('should use default values for missing fields in fresh config', async () => {
      mockConfigService.readDeploymentConfig.resolves({
        dataStoreType: 'neo4j',
      })

      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').resolves({ status: 200 })

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.deployment.graphDbType).to.equal('neo4j')
      expect(jsonArg.deployment.messageBrokerType).to.equal('kafka')
      expect(jsonArg.deployment.kvStoreType).to.equal('etcd')
    })

    it('should transition graphDb from pending to actual type when Python writes dataStoreType', async () => {
      // First request: Python hasn't written yet — readDeploymentConfig returns no dataStoreType
      mockConfigService.readDeploymentConfig.resolves({
        messageBrokerType: 'kafka',
        kvStoreType: 'etcd',
      })

      const handler = findHandler('/', 'get')
      const res1 = mockRes()
      const next1 = sinon.stub()

      const axiosModule = require('axios')
      const axiosStub = sinon.stub(axiosModule, 'get').resolves({ status: 200 })

      await handler({}, res1, next1)

      const firstResponse = res1.json.firstCall.args[0]
      expect(firstResponse.deployment.graphDbType).to.equal('pending')
      expect(firstResponse.services.graphDb).to.equal('pending')
      expect(firstResponse.serviceNames.graphDb).to.equal('Neo4j')

      // Second request: Python has now written dataStoreType to KV store
      mockConfigService.readDeploymentConfig.resolves({
        dataStoreType: 'arangodb',
        messageBrokerType: 'kafka',
        kvStoreType: 'etcd',
        vectorDbType: 'qdrant',
      })

      const res2 = mockRes()
      const next2 = sinon.stub()

      await handler({}, res2, next2)

      const secondResponse = res2.json.firstCall.args[0]
      expect(secondResponse.deployment.graphDbType).to.equal('arangodb')
      expect(secondResponse.serviceNames.graphDb).to.equal('ArangoDB')
      expect(secondResponse.services.graphDb).to.equal('healthy')
    })

    it('should transition graphDb from pending to neo4j when Python writes neo4j', async () => {
      mockConfigService.readDeploymentConfig.resolves({
        messageBrokerType: 'kafka',
        kvStoreType: 'etcd',
      })

      const handler = findHandler('/', 'get')
      const res1 = mockRes()
      const next1 = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').resolves({ status: 200 })

      await handler({}, res1, next1)

      expect(res1.json.firstCall.args[0].deployment.graphDbType).to.equal('pending')

      // Python writes neo4j
      mockConfigService.readDeploymentConfig.resolves({
        dataStoreType: 'neo4j',
        messageBrokerType: 'kafka',
        kvStoreType: 'etcd',
        vectorDbType: 'qdrant',
      })

      const res2 = mockRes()
      const next2 = sinon.stub()

      await handler({}, res2, next2)

      const secondResponse = res2.json.firstCall.args[0]
      expect(secondResponse.deployment.graphDbType).to.equal('neo4j')
      expect(secondResponse.serviceNames.graphDb).to.equal('Neo4j')
    })

    it('should mark all services as unhealthy when all fail', async () => {
      mockRedis.get.rejects(new Error('Redis down'))
      mockKafka.healthCheck.rejects(new Error('Kafka down'))
      mockMongo.healthCheck.rejects(new Error('Mongo down'))
      mockKV.healthCheck.rejects(new Error('KV down'))

      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').rejects(new Error('Connection refused'))

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('unhealthy')
      expect(jsonArg.services.redis).to.equal('unhealthy')
      expect(jsonArg.services.messageBroker).to.equal('unhealthy')
      expect(jsonArg.services.mongodb).to.equal('unhealthy')
      expect(jsonArg.services.KVStoreservice).to.equal('unhealthy')
    })

    it('should mark graphDb as unhealthy when arango health check fails', async () => {
      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').callsFake((url: string) => {
        if (url.includes('graph-db')) {
          return Promise.reject(new Error('connector unreachable'))
        }
        return Promise.resolve({ status: 200 })
      })

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('unhealthy')
      expect(jsonArg.services.graphDb).to.equal('unhealthy')
    })

    it('should mark graphDb as unhealthy when neo4j health check fails', async () => {
      mockAppConfig.deployment.dataStoreType = 'neo4j'
      router = createHealthRouter(container, cmContainer)

      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').callsFake((url: string) => {
        if (url.includes('graph-db')) {
          return Promise.reject(new Error('connector unreachable'))
        }
        return Promise.resolve({ status: 200 })
      })

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('unhealthy')
      expect(jsonArg.services.graphDb).to.equal('unhealthy')
    })

    describe('while the connector service is not accepting connections', () => {
      const refused = () => Object.assign(new Error('connect ECONNREFUSED 127.0.0.1:8088'), { code: 'ECONNREFUSED' })

      it('reports the graph and vector stores as unknown, not unhealthy, and the whole as unhealthy', async () => {
        mockAppConfig.deployment.dataStoreType = 'neo4j'
        router = createHealthRouter(container, cmContainer)
        const handler = findHandler('/', 'get')
        const res = mockRes()

        const axiosModule = require('axios')
        sinon.stub(axiosModule, 'get').rejects(refused())

        await handler({}, res, sinon.stub())

        const jsonArg = res.json.firstCall.args[0]
        expect(jsonArg.services.graphDb).to.equal('unknown')
        expect(jsonArg.services.vectorDb).to.equal('unknown')
        expect(jsonArg.status).to.equal('unhealthy')
      })

      it('still reports a store that answered badly as unhealthy', async () => {
        const handler = findHandler('/', 'get')
        const res = mockRes()

        const axiosModule = require('axios')
        sinon.stub(axiosModule, 'get').callsFake((url: string) =>
          url.includes('graph-db') ? Promise.resolve({ status: 503 }) : Promise.reject(refused()),
        )

        await handler({}, res, sinon.stub())

        const jsonArg = res.json.firstCall.args[0]
        expect(jsonArg.services.graphDb).to.equal('unhealthy')
        expect(jsonArg.services.vectorDb).to.equal('unknown')
      })
    })

    it('should call connector /health/graph-db for neo4j and mark healthy on 200', async () => {
      mockAppConfig.deployment.dataStoreType = 'neo4j'
      mockAppConfig.connectorBackend = 'http://localhost:8088'
      router = createHealthRouter(container, cmContainer)

      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      const axiosStub = sinon.stub(axiosModule, 'get').resolves({ status: 200 })

      await handler({}, res, next)

      const graphDbCall = axiosStub.getCalls().find(
        (c: any) => c.args[0].includes('graph-db'),
      )
      expect(graphDbCall).to.exist
      expect(graphDbCall!.args[0]).to.equal('http://localhost:8088/health/graph-db')
      // What is left of the route's 4.5s window, never above 5s.
      expect(graphDbCall!.args[1].timeout).to.be.within(250, 4500)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.services.graphDb).to.equal('healthy')
    })

    it('should log when graph-db health check times out', async () => {
      mockAppConfig.deployment.dataStoreType = 'neo4j'
      mockAppConfig.connectorBackend = 'http://localhost:8088'
      router = createHealthRouter(container, cmContainer)

      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const timeoutErr: any = new Error('timeout of 5000ms exceeded')
      timeoutErr.code = 'ECONNABORTED'
      timeoutErr.request = {} // as axios sets it: the request was sent, no answer came

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').callsFake((url: string) => {
        if (url.includes('graph-db')) {
          return Promise.reject(timeoutErr)
        }
        return Promise.resolve({ status: 200 })
      })

      const LoggerModule = require('../../../../src/libs/services/logger.service')
      // The router's logger is the one its module got at load: stub the class, not one instance.
      const warnStub = sinon.stub(LoggerModule.Logger.prototype, 'warn')

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.services.graphDb).to.equal('unhealthy')
      const changed = warnStub.getCalls().filter((c: any) => c.args[0] === 'health.check.changed')
      expect(changed.map((c: any) => [c.args[1].check, c.args[1].state, c.args[1].reason, c.args[1].error_class])).to.deep.equal([
        ['graph_db', 'unhealthy', 'timeout', 'timeout'],
      ])
    })

    it('should mark graphDb unhealthy when connector /health/graph-db returns non-200 (neo4j or arangodb)', async () => {
      mockAppConfig.deployment.dataStoreType = 'neo4j'
      mockAppConfig.connectorBackend = 'http://localhost:8088'
      router = createHealthRouter(container, cmContainer)

      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').callsFake((url: string) => {
        if (url.includes('graph-db')) {
          return Promise.resolve({ status: 503 })
        }
        return Promise.resolve({ status: 200 })
      })

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('unhealthy')
      expect(jsonArg.services.graphDb).to.equal('unhealthy')
    })

    it('should mark vectorDb as unhealthy when vector-db health check fails', async () => {
      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').callsFake((url: string) => {
        if (url.includes('health/vector-db')) {
          return Promise.reject(new Error('Vector DB connection refused'))
        }
        return Promise.resolve({ status: 200 })
      })

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('unhealthy')
      expect(jsonArg.services.vectorDb).to.equal('unhealthy')
    })

    it('should mark vectorDb as unhealthy when vector-db returns non-200', async () => {
      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').callsFake((url: string) => {
        if (url.includes('health/vector-db')) {
          return Promise.resolve({ status: 503 })
        }
        return Promise.resolve({ status: 200 })
      })

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('unhealthy')
      expect(jsonArg.services.vectorDb).to.equal('unhealthy')
    })

    it('should mark graphDb as unhealthy when arango returns non-200', async () => {
      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').callsFake((url: string) => {
        if (url.includes('graph-db')) {
          return Promise.resolve({ status: 503 })
        }
        return Promise.resolve({ status: 200 })
      })

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('unhealthy')
      expect(jsonArg.services.graphDb).to.equal('unhealthy')
    })

    it('should always return HTTP 200 even when services are unhealthy', async () => {
      mockRedis.get.rejects(new Error('Redis down'))
      mockKafka.healthCheck.rejects(new Error('Kafka down'))
      mockMongo.healthCheck.rejects(new Error('Mongo down'))
      mockKV.healthCheck.rejects(new Error('KV down'))

      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').rejects(new Error('Connection refused'))

      await handler({}, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.status.neverCalledWith(503)).to.be.true
    })

    it('should return valid ISO timestamp', async () => {
      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').resolves({ status: 200 })

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      const parsed = new Date(jsonArg.timestamp)
      expect(parsed.toISOString()).to.equal(jsonArg.timestamp)
    })

    it('should include all expected top-level keys in response', async () => {
      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').resolves({ status: 200 })

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg).to.have.property('status')
      expect(jsonArg).to.have.property('timestamp')
      expect(jsonArg).to.have.property('services')
      expect(jsonArg).to.have.property('serviceNames')
      expect(jsonArg).to.have.property('deployment')
    })

    it('should report the build of the Node.js process', async () => {
      const handler = findHandler('/', 'get')
      const res = mockRes()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').resolves({ status: 200 })

      await handler({}, res, sinon.stub())

      expect(res.json.firstCall.args[0].build).to.deep.equal(NODE_BUILD)
    })

    it('should include all expected deployment keys', async () => {
      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').resolves({ status: 200 })

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.deployment).to.have.property('kvStoreType')
      expect(jsonArg.deployment).to.have.property('messageBrokerType')
      expect(jsonArg.deployment).to.have.property('graphDbType')
      expect(jsonArg.deployment).to.have.property('redisMode')
    })

    it('reports the security profile the process runs, compatibility or hardened', async () => {
      const saved = process.env.PIPESHUB_HARDENED
      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').resolves({ status: 200 })
      const handler = findHandler('/', 'get')
      try {
        for (const [value, expected] of [['true', 'hardened'], ['false', 'compatibility'], [undefined, 'compatibility']] as const) {
          if (value === undefined) delete process.env.PIPESHUB_HARDENED
          else process.env.PIPESHUB_HARDENED = value
          const res = mockRes()
          await handler({}, res, sinon.stub())
          expect(res.json.firstCall.args[0].deployment.securityProfile, String(value)).to.equal(expected)
        }
      } finally {
        if (saved === undefined) delete process.env.PIPESHUB_HARDENED
        else process.env.PIPESHUB_HARDENED = saved
      }
    })

    it('passes an unexpected top-level exception to the error middleware', async () => {
      const handler = findHandler('/', 'get')
      const res = mockRes()
      const failure = new Error('unexpected serialization error')
      res.json = sinon.stub().throws(failure)
      const next = sinon.stub()
      await handler({}, res, next)
      expect(next.calledOnceWithExactly(failure)).to.be.true
    })

    it('should report healthy overall when only vectorDb is unhealthy', async () => {
      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').callsFake((url: string) => {
        if (url.includes('health/vector-db')) {
          return Promise.reject(new Error('Vector DB down'))
        }
        return Promise.resolve({ status: 200 })
      })

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('unhealthy')
      expect(jsonArg.services.vectorDb).to.equal('unhealthy')
      expect(jsonArg.services.redis).to.equal('healthy')
      expect(jsonArg.services.messageBroker).to.equal('healthy')
      expect(jsonArg.services.mongodb).to.equal('healthy')
    })

    it('should call connector /health/vector-db and mark healthy on 200', async () => {
      mockAppConfig.connectorBackend = 'http://localhost:8088'
      router = createHealthRouter(container, cmContainer)

      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      const axiosStub = sinon.stub(axiosModule, 'get').resolves({ status: 200 })

      await handler({}, res, next)

      const vectorDbCall = axiosStub.getCalls().find(
        (c: any) => c.args[0].includes('health/vector-db'),
      )
      expect(vectorDbCall).to.exist
      expect(vectorDbCall!.args[0]).to.equal('http://localhost:8088/health/vector-db')
    })

    it('should call connector /health/graph-db for arangodb and mark healthy on 200', async () => {
      mockAppConfig.deployment.dataStoreType = 'arangodb'
      mockAppConfig.connectorBackend = 'http://localhost:8088'
      router = createHealthRouter(container, cmContainer)

      const handler = findHandler('/', 'get')
      const res = mockRes()
      const next = sinon.stub()

      const axiosModule = require('axios')
      const axiosStub = sinon.stub(axiosModule, 'get').resolves({ status: 200 })

      await handler({}, res, next)

      const graphDbCall = axiosStub.getCalls().find(
        (c: any) => c.args[0].includes('graph-db'),
      )
      expect(graphDbCall).to.exist
      expect(graphDbCall!.args[0]).to.equal('http://localhost:8088/health/graph-db')

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.services.graphDb).to.equal('healthy')
    })
  })

  describe('GET / - vector store name', () => {
    for (const [vectorDbType, name] of [
      ['qdrant', 'Qdrant'],
      ['opensearch', 'OpenSearch'],
      ['redis', 'Redis'],
      ['pgvector', 'pgvector'],
    ]) {
      it(`should name the ${vectorDbType} vector store ${name}`, async () => {
        mockAppConfig.deployment = { ...mockAppConfig.deployment, vectorDbType }
        router = createHealthRouter(container, cmContainer)
        const handler = findHandler('/', 'get')
        const res = mockRes()

        const axiosModule = require('axios')
        sinon.stub(axiosModule, 'get').resolves({ status: 200 })

        await handler({}, res, sinon.stub())

        expect(res.json.firstCall.args[0].serviceNames.vectorDb).to.equal(name)
      })
    }
  })

  // =========================================================================
  // Deployment configuration combinations
  // =========================================================================
  describe('GET / - deployment configuration combinations', () => {
    const deploymentCombinations = [
      {
        name: 'arangodb + kafka + etcd',
        config: { dataStoreType: 'arangodb', messageBrokerType: 'kafka', kvStoreType: 'etcd', vectorDbType: 'qdrant' },
        expectedGraphDbName: 'ArangoDB',
        expectedBrokerName: 'Kafka',
        hasKVStoreService: true,
      },
      {
        name: 'neo4j + kafka + etcd',
        config: { dataStoreType: 'neo4j', messageBrokerType: 'kafka', kvStoreType: 'etcd', vectorDbType: 'qdrant' },
        expectedGraphDbName: 'Neo4j',
        expectedBrokerName: 'Kafka',
        hasKVStoreService: true,
      },
      {
        name: 'arangodb + redis + redis',
        config: { dataStoreType: 'arangodb', messageBrokerType: 'redis', kvStoreType: 'redis', vectorDbType: 'qdrant' },
        expectedGraphDbName: 'ArangoDB',
        expectedBrokerName: 'Redis Streams',
        hasKVStoreService: false,
      },
      {
        name: 'neo4j + redis + redis',
        config: { dataStoreType: 'neo4j', messageBrokerType: 'redis', kvStoreType: 'redis', vectorDbType: 'qdrant' },
        expectedGraphDbName: 'Neo4j',
        expectedBrokerName: 'Redis Streams',
        hasKVStoreService: false,
      },
      {
        name: 'arangodb + kafka + redis',
        config: { dataStoreType: 'arangodb', messageBrokerType: 'kafka', kvStoreType: 'redis', vectorDbType: 'qdrant' },
        expectedGraphDbName: 'ArangoDB',
        expectedBrokerName: 'Kafka',
        hasKVStoreService: false,
      },
      {
        name: 'neo4j + redis + etcd',
        config: { dataStoreType: 'neo4j', messageBrokerType: 'redis', kvStoreType: 'etcd', vectorDbType: 'qdrant' },
        expectedGraphDbName: 'Neo4j',
        expectedBrokerName: 'Redis Streams',
        hasKVStoreService: true,
      },
    ]

    for (const combo of deploymentCombinations) {
      describe(`deployment: ${combo.name}`, () => {
        beforeEach(() => {
          mockAppConfig.deployment = { ...combo.config }
          router = createHealthRouter(container, cmContainer)
        })

        it(`should show graphDb as ${combo.expectedGraphDbName}`, async () => {
          const handler = findHandler('/', 'get')
          const res = mockRes()
          const next = sinon.stub()

          const axiosModule = require('axios')
          sinon.stub(axiosModule, 'get').resolves({ status: 200 })

          await handler({}, res, next)

          const jsonArg = res.json.firstCall.args[0]
          expect(jsonArg.serviceNames.graphDb).to.equal(combo.expectedGraphDbName)
          expect(jsonArg.deployment.graphDbType).to.equal(combo.config.dataStoreType)
        })

        it(`should show messageBroker as ${combo.expectedBrokerName}`, async () => {
          const handler = findHandler('/', 'get')
          const res = mockRes()
          const next = sinon.stub()

          const axiosModule = require('axios')
          sinon.stub(axiosModule, 'get').resolves({ status: 200 })

          await handler({}, res, next)

          const jsonArg = res.json.firstCall.args[0]
          expect(jsonArg.serviceNames.messageBroker).to.equal(combo.expectedBrokerName)
          expect(jsonArg.deployment.messageBrokerType).to.equal(combo.config.messageBrokerType)
        })

        it(`should ${combo.hasKVStoreService ? 'include' : 'exclude'} KVStoreservice`, async () => {
          const handler = findHandler('/', 'get')
          const res = mockRes()
          const next = sinon.stub()

          const axiosModule = require('axios')
          sinon.stub(axiosModule, 'get').resolves({ status: 200 })

          await handler({}, res, next)

          const jsonArg = res.json.firstCall.args[0]
          if (combo.hasKVStoreService) {
            expect(jsonArg.services.KVStoreservice).to.exist
            expect(jsonArg.serviceNames.KVStoreservice).to.equal('etcd')
          } else {
            expect(jsonArg.services.KVStoreservice).to.be.undefined
          }
        })

        it('should report correct kvStoreType in deployment', async () => {
          const handler = findHandler('/', 'get')
          const res = mockRes()
          const next = sinon.stub()

          const axiosModule = require('axios')
          sinon.stub(axiosModule, 'get').resolves({ status: 200 })

          await handler({}, res, next)

          const jsonArg = res.json.firstCall.args[0]
          expect(jsonArg.deployment.kvStoreType).to.equal(combo.config.kvStoreType)
        })
      })
    }
  })

  describe('GET /services - combined services health check', () => {
    let axiosModule: any

    beforeEach(() => {
      axiosModule = require('axios')
      clearServiceHealthChecks()
    })

    afterEach(() => {
      clearServiceHealthChecks()
    })

    it('the process watches the alerting services itself: one ERROR at five minutes down, none before, one per outage', async () => {
      const clock = sinon.useFakeTimers({
        now: 1_000_000,
        toFake: ['Date', 'setInterval', 'clearInterval'],
      });
      const probed: string[] = [];
      let indexingUp = false;
      sinon.stub(axiosModule, 'get').callsFake((...args: unknown[]) => {
        const url = String(args[0]);
        probed.push(url);
        return url.startsWith('http://indexing') && !indexingUp
          ? Promise.reject(new Error('connect ECONNREFUSED'))
          : Promise.resolve({ status: 200, data: { status: 'healthy' } });
      });
      const LoggerModule = require('../../../../src/libs/services/logger.service');
      const errorStub = sinon.stub(LoggerModule.Logger.prototype, 'error');
      const timer = watchServiceOutages(
        {
          aiBackend: 'http://query',
          connectorBackend: 'http://connector',
          indexingBackend: 'http://indexing',
        } as never,
        15_000,
      );
      try {
        const alerts = async (): Promise<string[]> => {
          await clock.tickAsync(15_000);
          return errorStub
            .getCalls()
            .filter((c: any) => c.args[0] === 'health.service.down')
            .map((c: any) => c.args[1].service);
        };
        // The first failed probe starts the outage; the probe 300 s after it alerts, and no other probe does.
        for (let probe = 1; probe <= 20; probe += 1)
          expect(await alerts(), `probe ${probe}`).to.deep.equal([]);
        expect(await alerts()).to.deep.equal(['indexing']);
        for (let probe = 22; probe <= 60; probe += 1)
          expect(await alerts(), `probe ${probe}`).to.deep.equal(['indexing']);
        indexingUp = true;
        await alerts();
        indexingUp = false;
        for (let probe = 1; probe <= 20; probe += 1)
          expect(await alerts()).to.deep.equal(['indexing']);
        expect(await alerts()).to.deep.equal(['indexing', 'indexing']); // a new outage alerts again
        expect(
          probed.some((url) => url.includes(':8002')),
          'the optional embedding service is not watched',
        ).to.equal(false);
        // readiness's probe: a proxy the pod sets, a redirect or a retried blip never decides it
        expect(axiosModule.get.firstCall.args[1]).to.deep.include({
          proxy: false,
          maxRedirects: 0,
          'axios-retry': { retries: 0 },
        });
      } finally {
        clearInterval(timer);
        clock.restore();
      }
    });

    it('a service answering 200 degraded is serving: five minutes of it alert nothing, and it ends an outage', async () => {
      const clock = sinon.useFakeTimers({
        now: 1_000_000,
        toFake: ['Date', 'setInterval', 'clearInterval'],
      });
      let connector: 'down' | 'degraded' = 'degraded';
      sinon.stub(axiosModule, 'get').callsFake((...args: unknown[]) => {
        const url = String(args[0]);
        if (!url.startsWith('http://connector'))
          return Promise.resolve({ status: 200, data: { status: 'healthy' } });
        return connector === 'down'
          ? Promise.reject(new Error('connect ECONNREFUSED'))
          : Promise.resolve({ status: 200, data: { status: 'degraded' } });
      });
      const LoggerModule = require('../../../../src/libs/services/logger.service');
      const errorStub = sinon.stub(LoggerModule.Logger.prototype, 'error');
      const timer = watchServiceOutages(
        {
          aiBackend: 'http://query',
          connectorBackend: 'http://connector',
          indexingBackend: 'http://indexing',
        } as never,
        15_000,
      );
      try {
        const alerts = async (): Promise<number> => {
          await clock.tickAsync(15_000);
          return errorStub
            .getCalls()
            .filter((c: any) => c.args[0] === 'health.service.down').length;
        };
        for (let probe = 1; probe <= 30; probe += 1)
          expect(await alerts(), `degraded probe ${probe}`).to.equal(0);
        // Down for 285 s, then degraded: the outage ends, so the next one starts its five minutes again.
        connector = 'down';
        for (let probe = 1; probe <= 20; probe += 1) await alerts();
        connector = 'degraded';
        await alerts();
        connector = 'down';
        for (let probe = 1; probe <= 20; probe += 1)
          expect(await alerts(), `down again, probe ${probe}`).to.equal(0);
        expect(await alerts()).to.equal(1);
      } finally {
        clearInterval(timer);
        clock.restore();
      }
    });

    it('reports no added check by default, and the answer carries no details', async () => {
      sinon.stub(axiosModule, 'get').callsFake(() => Promise.resolve({ status: 200, data: { status: 'healthy' } }))
      const handler = findHandler('/services', 'get')
      const res = mockRes()
      await handler({}, res, sinon.stub())
      const answer = res.json.firstCall.args[0]
      expect(answer.status).to.equal('healthy')
      expect(Object.keys(answer.services).sort()).to.deep.equal(['connector', 'docling', 'embedding', 'indexing', 'query'])
      expect(answer.details).to.equal(undefined)
    })

    it('an added check is reported under its name; a critical one that is not ok makes the answer unhealthy', async () => {
      sinon.stub(axiosModule, 'get').callsFake(() => Promise.resolve({ status: 200, data: { status: 'healthy' } }))
      const handler = findHandler('/services', 'get')
      let status: 'ok' | 'degraded' = 'degraded'
      addServiceHealthCheck({
        name: 'publishedSettings',
        critical: true,
        view: () => (status === 'ok' ? { status } : { status, detail: 'still publishing' }),
      })
      addServiceHealthCheck({ name: 'optional', critical: false, view: () => ({ status: 'degraded' }) })
      const pendingRes = mockRes()
      await handler({}, pendingRes, sinon.stub())
      const pending = pendingRes.json.firstCall.args[0]
      expect(pending.status).to.equal('unhealthy')
      expect(pending.services.publishedSettings).to.equal('unhealthy')
      // Not critical: never in GET /services, so no probe or health gate reads it.
      expect(pending.services.optional).to.equal(undefined)
      expect(pending.details).to.deep.equal({ publishedSettings: 'still publishing' })
      status = 'ok'
      const res = mockRes()
      await handler({}, res, sinon.stub())
      const ready = res.json.firstCall.args[0]
      expect(ready.status).to.equal('healthy')
      expect(ready.services.publishedSettings).to.equal('healthy')
      expect(ready.details).to.equal(undefined)
    })

    it('should have a handler for /services', () => {
      const handler = findHandler('/services', 'get')
      expect(handler).to.be.a('function')
    })

    it('should return healthy when both ai and connector services are healthy', async () => {
      sinon.stub(axiosModule, 'get').callsFake((url: string) => {
        return Promise.resolve({ status: 200, data: { status: 'healthy' } })
      })

      const handler = findHandler('/services', 'get')
      const res = mockRes()
      const next = sinon.stub()

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('healthy')
      expect(jsonArg.services.query).to.equal('healthy')
      expect(jsonArg.services.connector).to.equal('healthy')
      expect(res.status.calledWith(200)).to.be.true
    })

    it('should return unhealthy when ai service is down', async () => {
      sinon.stub(axiosModule, 'get').callsFake((url: string) => {
        if (url.includes('8000')) {
          return Promise.reject(new Error('Connection refused'))
        }
        return Promise.resolve({ status: 200, data: { status: 'healthy' } })
      })

      const handler = findHandler('/services', 'get')
      const res = mockRes()
      const next = sinon.stub()

      await handler({}, res, next)

      expect(res.status.calledWith(200)).to.be.true
      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('unhealthy')
      expect(jsonArg.services.query).to.equal('unhealthy')
      expect(jsonArg.services.connector).to.equal('healthy')
    })

    it('should return unhealthy when connector service is down', async () => {
      sinon.stub(axiosModule, 'get').callsFake((url: string) => {
        if (url.includes('8088')) {
          return Promise.reject(new Error('Connection refused'))
        }
        return Promise.resolve({ status: 200, data: { status: 'healthy' } })
      })

      const handler = findHandler('/services', 'get')
      const res = mockRes()
      const next = sinon.stub()

      await handler({}, res, next)

      expect(res.status.calledWith(200)).to.be.true
      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('unhealthy')
      expect(jsonArg.services.connector).to.equal('unhealthy')
    })

    it('should return unhealthy when both services are down', async () => {
      sinon.stub(axiosModule, 'get').rejects(new Error('Connection refused'))

      const handler = findHandler('/services', 'get')
      const res = mockRes()
      const next = sinon.stub()

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('unhealthy')
      expect(jsonArg.services.query).to.equal('unhealthy')
      expect(jsonArg.services.connector).to.equal('unhealthy')
    })

    it('should return unhealthy when service returns non-healthy data', async () => {
      sinon.stub(axiosModule, 'get').resolves({
        status: 200,
        data: { status: 'degraded' },
      })

      const handler = findHandler('/services', 'get')
      const res = mockRes()
      const next = sinon.stub()

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('unhealthy')
    })

    it('counts a connector service answering 200 degraded as up, and no other service', async () => {
      sinon.stub(axiosModule, 'get').callsFake((...args: unknown[]) =>
        Promise.resolve({
          status: 200,
          data: { status: String(args[0]).includes('8088') || String(args[0]).includes('8091') ? 'degraded' : 'healthy' },
        }),
      )

      const handler = findHandler('/services', 'get')
      const res = mockRes()

      await handler({}, res, sinon.stub())

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('healthy')
      expect(jsonArg.services.query).to.equal('healthy')
      expect(jsonArg.services.connector).to.equal('healthy')
      expect(jsonArg.services.indexing).to.equal('unhealthy')
    })

    it('reports the connector service unhealthy when its 200 names a status that is not serving', async () => {
      sinon.stub(axiosModule, 'get').callsFake((...args: unknown[]) =>
        Promise.resolve({
          status: 200,
          data: { status: String(args[0]).includes('8088') ? 'fail' : 'healthy' },
        }),
      )

      const handler = findHandler('/services', 'get')
      const res = mockRes()

      await handler({}, res, sinon.stub())

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('unhealthy')
      expect(jsonArg.services.connector).to.equal('unhealthy')
    })

    it('should handle unexpected error in overall try-catch', async () => {
      // Make Promise.allSettled itself throw by breaking axiosModule
      sinon.stub(axiosModule, 'get').throws(new Error('Unexpected'))

      const handler = findHandler('/services', 'get')
      const res = mockRes()
      const next = sinon.stub()

      await handler({}, res, next)

      expect(res.status.calledWith(200)).to.be.true
      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('unhealthy')
      expect(jsonArg.services.query).to.equal('unknown')
      expect(jsonArg.services.connector).to.equal('unknown')
    })

    it('should still be healthy when only indexing is down (non-critical)', async () => {
      sinon.stub(axiosModule, 'get').callsFake((url: string) => {
        if (url.includes('8091')) {
          return Promise.reject(new Error('Indexing down'))
        }
        return Promise.resolve({ status: 200, data: { status: 'healthy' } })
      })

      const handler = findHandler('/services', 'get')
      const res = mockRes()
      const next = sinon.stub()

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('healthy')
      expect(jsonArg.services.query).to.equal('healthy')
      expect(jsonArg.services.connector).to.equal('healthy')
      expect(jsonArg.services.indexing).to.equal('unhealthy')
    })

    it('should still be healthy when only docling is down (non-critical)', async () => {
      sinon.stub(axiosModule, 'get').callsFake((url: string) => {
        if (url.includes('8081')) {
          return Promise.reject(new Error('Docling down'))
        }
        return Promise.resolve({ status: 200, data: { status: 'healthy' } })
      })

      const handler = findHandler('/services', 'get')
      const res = mockRes()
      const next = sinon.stub()

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('healthy')
      expect(jsonArg.services.docling).to.equal('unhealthy')
    })

    it('should still be healthy when only embedding is down (non-critical)', async () => {
      sinon.stub(axiosModule, 'get').callsFake((url: string) => {
        if (url.includes('8002')) {
          return Promise.reject(new Error('Embedding down'))
        }
        return Promise.resolve({ status: 200, data: { status: 'healthy' } })
      })

      const handler = findHandler('/services', 'get')
      const res = mockRes()
      const next = sinon.stub()

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('healthy')
      expect(jsonArg.services.embedding).to.equal('unhealthy')
    })

    it('should still be healthy when both indexing and docling are down', async () => {
      sinon.stub(axiosModule, 'get').callsFake((url: string) => {
        if (url.includes('8091') || url.includes('8081')) {
          return Promise.reject(new Error('Service down'))
        }
        return Promise.resolve({ status: 200, data: { status: 'healthy' } })
      })

      const handler = findHandler('/services', 'get')
      const res = mockRes()
      const next = sinon.stub()

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('healthy')
      expect(jsonArg.services.indexing).to.equal('unhealthy')
      expect(jsonArg.services.docling).to.equal('unhealthy')
      expect(jsonArg.services.query).to.equal('healthy')
      expect(jsonArg.services.connector).to.equal('healthy')
    })

    it('should use DOCLING_BACKEND env var for docling health check URL', async () => {
      process.env.DOCLING_BACKEND = 'http://custom-docling:9090'

      // Re-create router to pick up new env var
      router = createHealthRouter(container, cmContainer)
      const handler = router.stack.find(
        (l: any) => l.route && l.route.path === '/services' && l.route.methods.get,
      )?.route.stack.at(-1).handle

      const axiosStub = sinon.stub(axiosModule, 'get').resolves({
        status: 200,
        data: { status: 'healthy' },
      })

      const res = mockRes()
      const next = sinon.stub()

      await handler({}, res, next)

      const doclingCall = axiosStub.getCalls().find(
        (c: any) => c.args[0].includes('custom-docling:9090'),
      )
      expect(doclingCall).to.exist
      expect(doclingCall!.args[0]).to.equal('http://custom-docling:9090/health')

      delete process.env.DOCLING_BACKEND
    })

    it('should default docling URL to http://localhost:8081 when env not set', async () => {
      delete process.env.DOCLING_BACKEND
      router = createHealthRouter(container, cmContainer)
      const handler = router.stack.find(
        (l: any) => l.route && l.route.path === '/services' && l.route.methods.get,
      )?.route.stack.at(-1).handle

      const axiosStub = sinon.stub(axiosModule, 'get').resolves({
        status: 200,
        data: { status: 'healthy' },
      })

      const res = mockRes()
      const next = sinon.stub()

      await handler({}, res, next)

      const doclingCall = axiosStub.getCalls().find(
        (c: any) => c.args[0].includes('8081'),
      )
      expect(doclingCall).to.exist
      expect(doclingCall!.args[0]).to.equal('http://localhost:8081/health')
    })

    it('should use EMBEDDING_SERVER_URL env var for embedding health check URL', async () => {
      process.env.EMBEDDING_SERVER_URL = 'http://custom-embedding:9002'

      router = createHealthRouter(container, cmContainer)
      const handler = router.stack.find(
        (l: any) => l.route && l.route.path === '/services' && l.route.methods.get,
      )?.route.stack.at(-1).handle

      const axiosStub = sinon.stub(axiosModule, 'get').resolves({
        status: 200,
        data: { status: 'healthy' },
      })

      const res = mockRes()
      const next = sinon.stub()

      await handler({}, res, next)

      const embeddingCall = axiosStub.getCalls().find(
        (c: any) => c.args[0].includes('custom-embedding:9002'),
      )
      expect(embeddingCall).to.exist
      expect(embeddingCall!.args[0]).to.equal('http://custom-embedding:9002/health')

      delete process.env.EMBEDDING_SERVER_URL
    })

    it('should default embedding URL to http://localhost:8002 when env not set', async () => {
      delete process.env.EMBEDDING_SERVER_URL
      router = createHealthRouter(container, cmContainer)
      const handler = router.stack.find(
        (l: any) => l.route && l.route.path === '/services' && l.route.methods.get,
      )?.route.stack.at(-1).handle

      const axiosStub = sinon.stub(axiosModule, 'get').resolves({
        status: 200,
        data: { status: 'healthy' },
      })

      const res = mockRes()
      const next = sinon.stub()

      await handler({}, res, next)

      const embeddingCall = axiosStub.getCalls().find(
        (c: any) => c.args[0].includes('8002'),
      )
      expect(embeddingCall).to.exist
      expect(embeddingCall!.args[0]).to.equal('http://localhost:8002/health')
    })

    it('should mark service as unhealthy when it returns 200 but no data', async () => {
      sinon.stub(axiosModule, 'get').resolves({ status: 200, data: null })

      const handler = findHandler('/services', 'get')
      const res = mockRes()
      const next = sinon.stub()

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('unhealthy')
      expect(jsonArg.services.query).to.equal('unhealthy')
      expect(jsonArg.services.connector).to.equal('unhealthy')
    })

    it('should mark service as unhealthy when it returns non-200 status', async () => {
      sinon.stub(axiosModule, 'get').resolves({
        status: 503,
        data: { status: 'healthy' },
      })

      const handler = findHandler('/services', 'get')
      const res = mockRes()
      const next = sinon.stub()

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('unhealthy')
      expect(jsonArg.services.query).to.equal('unhealthy')
    })

    it('should always return HTTP 200 for /services even when all are down', async () => {
      sinon.stub(axiosModule, 'get').rejects(new Error('All services down'))

      const handler = findHandler('/services', 'get')
      const res = mockRes()
      const next = sinon.stub()

      await handler({}, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.status.neverCalledWith(503)).to.be.true
    })

    it('should include valid timestamp in /services response', async () => {
      sinon.stub(axiosModule, 'get').resolves({
        status: 200,
        data: { status: 'healthy' },
      })

      const handler = findHandler('/services', 'get')
      const res = mockRes()
      const next = sinon.stub()

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.timestamp).to.be.a('string')
      const parsed = new Date(jsonArg.timestamp)
      expect(parsed.toISOString()).to.equal(jsonArg.timestamp)
    })

    it('should include all service keys in response', async () => {
      sinon.stub(axiosModule, 'get').resolves({
        status: 200,
        data: { status: 'healthy' },
      })

      const handler = findHandler('/services', 'get')
      const res = mockRes()
      const next = sinon.stub()

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.services).to.have.property('query')
      expect(jsonArg.services).to.have.property('connector')
      expect(jsonArg.services).to.have.property('indexing')
      expect(jsonArg.services).to.have.property('docling')
      expect(jsonArg.services).to.have.property('embedding')
    })

    it('should include all service keys as unknown in error fallback', async () => {
      sinon.stub(axiosModule, 'get').throws(new Error('Unexpected'))

      const handler = findHandler('/services', 'get')
      const res = mockRes()
      const next = sinon.stub()

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.services.query).to.equal('unknown')
      expect(jsonArg.services.connector).to.equal('unknown')
      expect(jsonArg.services.indexing).to.equal('unknown')
      expect(jsonArg.services.docling).to.equal('unknown')
      expect(jsonArg.services.embedding).to.equal('unknown')
    })

    it('should report per-service status independently', async () => {
      sinon.stub(axiosModule, 'get').callsFake((url: string) => {
        if (url.includes('8000')) {
          return Promise.resolve({ status: 200, data: { status: 'healthy' } })
        }
        if (url.includes('8088')) {
          return Promise.reject(new Error('Connector down'))
        }
        if (url.includes('8091')) {
          return Promise.resolve({ status: 200, data: { status: 'healthy' } })
        }
        if (url.includes('8002')) {
          return Promise.resolve({ status: 200, data: { status: 'healthy' } })
        }
        // docling
        return Promise.reject(new Error('Docling down'))
      })

      const handler = findHandler('/services', 'get')
      const res = mockRes()
      const next = sinon.stub()

      await handler({}, res, next)

      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('unhealthy')
      expect(jsonArg.services.query).to.equal('healthy')
      expect(jsonArg.services.connector).to.equal('unhealthy')
      expect(jsonArg.services.indexing).to.equal('healthy')
      expect(jsonArg.services.docling).to.equal('unhealthy')
      expect(jsonArg.services.embedding).to.equal('healthy')
    })

    it('should use correct backend URLs from appConfig', async () => {
      const axiosStub = sinon.stub(axiosModule, 'get').resolves({
        status: 200,
        data: { status: 'healthy' },
      })

      const handler = findHandler('/services', 'get')
      const res = mockRes()
      const next = sinon.stub()

      await handler({}, res, next)

      const urls = axiosStub.getCalls().map((c: any) => c.args[0])
      expect(urls).to.include('http://localhost:8000/health')
      expect(urls).to.include('http://localhost:8088/health')
      expect(urls).to.include('http://localhost:8091/health')
      expect(urls).to.include('http://localhost:8081/health')
      expect(urls).to.include('http://localhost:8002/health')
    })

    describe('parsing + extraction services (USE_PARSING_SERVICE)', () => {
      beforeEach(() => {
        delete process.env.USE_PARSING_SERVICE
        delete process.env.PARSING_SERVICE_URL
        delete process.env.EXTRACTION_SERVICE_URL
      })

      afterEach(() => {
        delete process.env.USE_PARSING_SERVICE
        delete process.env.PARSING_SERVICE_URL
        delete process.env.EXTRACTION_SERVICE_URL
      })

      it('should not include parsing/extraction keys when USE_PARSING_SERVICE is not set', async () => {
        sinon.stub(axiosModule, 'get').resolves({
          status: 200,
          data: { status: 'healthy' },
        })

        const handler = findHandler('/services', 'get')
        const res = mockRes()
        const next = sinon.stub()

        await handler({}, res, next)

        const jsonArg = res.json.firstCall.args[0]
        expect(jsonArg.services).to.not.have.property('parsing')
        expect(jsonArg.services).to.not.have.property('extraction')
      })

      it('should include parsing/extraction as healthy when enabled and probes succeed', async () => {
        process.env.USE_PARSING_SERVICE = 'true'
        sinon.stub(axiosModule, 'get').resolves({
          status: 200,
          data: { status: 'healthy' },
        })

        const handler = findHandler('/services', 'get')
        const res = mockRes()
        const next = sinon.stub()

        await handler({}, res, next)

        const jsonArg = res.json.firstCall.args[0]
        expect(jsonArg.services.parsing).to.equal('healthy')
        expect(jsonArg.services.extraction).to.equal('healthy')
      })

      it('should probe default parsing/extraction URLs when enabled', async () => {
        process.env.USE_PARSING_SERVICE = 'true'
        const axiosStub = sinon.stub(axiosModule, 'get').resolves({
          status: 200,
          data: { status: 'healthy' },
        })

        const handler = findHandler('/services', 'get')
        const res = mockRes()
        const next = sinon.stub()

        await handler({}, res, next)

        const urls = axiosStub.getCalls().map((c: any) => c.args[0])
        expect(urls).to.include('http://localhost:8092/health')
        expect(urls).to.include('http://localhost:8093/health')
      })

      it('should use PARSING_SERVICE_URL and EXTRACTION_SERVICE_URL env vars', async () => {
        process.env.USE_PARSING_SERVICE = 'true'
        process.env.PARSING_SERVICE_URL = 'http://custom-parsing:9092'
        process.env.EXTRACTION_SERVICE_URL = 'http://custom-extraction:9093'
        const axiosStub = sinon.stub(axiosModule, 'get').resolves({
          status: 200,
          data: { status: 'healthy' },
        })

        const handler = findHandler('/services', 'get')
        const res = mockRes()
        const next = sinon.stub()

        await handler({}, res, next)

        const urls = axiosStub.getCalls().map((c: any) => c.args[0])
        expect(urls).to.include('http://custom-parsing:9092/health')
        expect(urls).to.include('http://custom-extraction:9093/health')
      })

      it('should stay healthy overall when parsing/extraction are down (non-critical)', async () => {
        process.env.USE_PARSING_SERVICE = 'true'
        sinon.stub(axiosModule, 'get').callsFake((url: string) => {
          if (url.includes('8092') || url.includes('8093')) {
            return Promise.reject(new Error('Service down'))
          }
          return Promise.resolve({ status: 200, data: { status: 'healthy' } })
        })

        const handler = findHandler('/services', 'get')
        const res = mockRes()
        const next = sinon.stub()

        await handler({}, res, next)

        const jsonArg = res.json.firstCall.args[0]
        expect(jsonArg.status).to.equal('healthy')
        expect(jsonArg.services.parsing).to.equal('unhealthy')
        expect(jsonArg.services.extraction).to.equal('unhealthy')
      })

      it('should include parsing/extraction as unknown in error fallback when enabled', async () => {
        process.env.USE_PARSING_SERVICE = 'true'
        sinon.stub(axiosModule, 'get').throws(new Error('Unexpected'))

        const handler = findHandler('/services', 'get')
        const res = mockRes()
        const next = sinon.stub()

        await handler({}, res, next)

        const jsonArg = res.json.firstCall.args[0]
        expect(jsonArg.services.parsing).to.equal('unknown')
        expect(jsonArg.services.extraction).to.equal('unknown')
      })
    })
  })

  describe('GET /services/extra - added checks for an admin', () => {
    afterEach(() => {
      clearServiceHealthChecks()
    })

    function extraRoute() {
      return router.stack.find(
        (l: any) => l.route && l.route.path === '/services/extra' && l.route.methods.get,
      ).route
    }

    it('authenticates, checks scope and the instance-admin guard before the handler', () => {
      const stack = extraRoute().stack
      expect(stack).to.have.length(4)
      expect(stack[2].handle).to.equal(platformAdminCheck)
    })

    it('refuses a caller with no account before any check is read', async () => {
      const view = sinon.stub().returns({ status: 'degraded' })
      addServiceHealthCheck({ name: 'optional', critical: false, view })
      const next = sinon.stub()
      await extraRoute().stack[2].handle({ headers: {} }, { ...mockRes(), setHeader: sinon.stub() }, next)
      expect(next.firstCall.args[0]).to.be.instanceOf(Error)
      expect(view.called).to.be.false
    })

    it('reports each check that is not critical, with its detail, and no critical one', async () => {
      addServiceHealthCheck({ name: 'optional', critical: false, view: () => ({ status: 'degraded', detail: 'not seen lately' }) })
      addServiceHealthCheck({ name: 'quiet', critical: false, view: () => ({ status: 'ok' }) })
      addServiceHealthCheck({ name: 'publishedSettings', critical: true, view: () => ({ status: 'ok' }) })
      const res = { ...mockRes(), setHeader: sinon.stub() }
      extraRoute().stack.at(-1).handle({}, res, sinon.stub())
      expect(res.json.firstCall.args[0]).to.deep.equal({
        services: { optional: 'unhealthy', quiet: 'healthy' },
        details: { optional: 'not seen lately' },
      })
      expect(res.setHeader.calledWith('Cache-Control', 'no-store')).to.be.true
    })

    it('reports a check\'s reason code beside its detail', () => {
      addServiceHealthCheck({ name: 'optional', critical: false, view: () => ({ status: 'degraded', detail: 'waiting', reason: 'not_configured' }) })
      addServiceHealthCheck({ name: 'quiet', critical: false, view: () => ({ status: 'ok' }) })
      const res = { ...mockRes(), setHeader: sinon.stub() }
      extraRoute().stack.at(-1).handle({}, res, sinon.stub())
      expect(res.json.firstCall.args[0]).to.deep.equal({
        services: { optional: 'unhealthy', quiet: 'healthy' },
        details: { optional: 'waiting' },
        reasons: { optional: 'not_configured' },
      })
    })

    it('answers an empty list when nothing was added', () => {
      const res = { ...mockRes(), setHeader: sinon.stub() }
      extraRoute().stack.at(-1).handle({}, res, sinon.stub())
      expect(res.json.firstCall.args[0]).to.deep.equal({ services: {} })
    })
  })

  describe('GET /updates - the update notice for an admin', () => {
    function updatesRoute() {
      return router.stack.find(
        (l: any) => l.route && l.route.path === '/updates' && l.route.methods.get,
      ).route
    }

    it('authenticates, checks scope and the instance-admin guard before the handler', () => {
      const stack = updatesRoute().stack
      expect(stack).to.have.length(4)
      expect(stack[2].handle).to.equal(platformAdminCheck)
    })

    it('answers the checker for the running version and the one-click state, never cached', async () => {
      const answer = { enabled: true, current: NODE_BUILD.version, latest: null, updateAvailable: false, checkedAt: null, upgradeTag: null }
      const oneClick = { available: true, requested: false, report: null }
      const status = sinon.stub(updateChecker, 'status').resolves(answer)
      sinon.stub(updateHelper, 'oneClickUpgrade').resolves(oneClick)
      const res = { ...mockRes(), set: sinon.stub() }
      await updatesRoute().stack.at(-1).handle({}, res, sinon.stub())
      expect(status.calledOnceWithExactly(NODE_BUILD.version)).to.be.true
      expect(res.set.calledWith('Cache-Control', 'no-store')).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({ ...answer, oneClick })
    })

    it('offers no one-click upgrade when the check is off', async () => {
      sinon.stub(updateChecker, 'status').resolves({ enabled: false, current: null, latest: null, updateAvailable: false, checkedAt: null, upgradeTag: null })
      const helper = sinon.stub(updateHelper, 'oneClickUpgrade')
      const res = { ...mockRes(), set: sinon.stub() }
      await updatesRoute().stack.at(-1).handle({}, res, sinon.stub())
      expect(helper.called).to.be.false
      expect(res.json.firstCall.args[0].oneClick).to.deep.equal({ available: false, requested: false, report: null })
    })

    it('hands a failure to the error handler', async () => {
      sinon.stub(updateChecker, 'status').rejects(new Error('boom'))
      const next = sinon.stub()
      await updatesRoute().stack.at(-1).handle({}, { ...mockRes(), set: sinon.stub() }, next)
      expect(next.firstCall.args[0]).to.be.instanceOf(Error)
    })
  })

  describe('POST /updates/upgrade - "Upgrade now" from the update notice', () => {
    const offered = {
      enabled: true,
      current: '1.3.0',
      latest: { version: '1.4.0', name: '1.4.0', url: 'https://github.com/pipeshub-ai/pipeshub-ai/releases/tag/v1.4.0', publishedAt: null },
      updateAvailable: true,
      checkedAt: null,
      upgradeTag: '1.4.0',
    }
    const ready = { available: true, requested: false, report: null }

    function upgradeRoute() {
      return router.stack.find(
        (l: any) => l.route && l.route.path === '/updates/upgrade' && l.route.methods.post,
      ).route
    }
    async function call(body: unknown) {
      const res = mockRes()
      const next = sinon.stub()
      await upgradeRoute().stack.at(-1).handle({ body }, res, next)
      return { res, error: next.firstCall?.args[0] }
    }

    it('authenticates, refuses tokens, checks scope, the instance-admin guard and the body before the handler', () => {
      const stack = upgradeRoute().stack
      expect(stack).to.have.length(6)
      expect(stack[1].handle).to.equal(requireSessionAuth)
      expect(stack[3].handle).to.equal(platformAdminCheck)
    })

    it('leaves the offered release for the host helper', async () => {
      sinon.stub(updateChecker, 'status').resolves(offered)
      sinon.stub(updateHelper, 'oneClickUpgrade').resolves(ready)
      const request = sinon.stub(updateHelper, 'requestUpgrade').resolves()
      const { res, error } = await call({ version: '1.4.0' })
      expect(error).to.equal(undefined)
      expect(request.calledOnceWithExactly('1.4.0')).to.be.true
      expect(res.status.calledWith(202)).to.be.true
    })

    it('refuses any other version, or none, and leaves nothing', async () => {
      sinon.stub(updateChecker, 'status').resolves(offered)
      sinon.stub(updateHelper, 'oneClickUpgrade').resolves(ready)
      const request = sinon.stub(updateHelper, 'requestUpgrade').resolves()
      for (const body of [{ version: '1.2.0' }, { version: '1.4.0-slim' }, {}, null, 'x']) {
        expect((await call(body)).error).to.be.instanceOf(BadRequestError)
      }
      expect(request.called).to.be.false
    })

    it('refuses when no newer release is offered', async () => {
      sinon.stub(updateChecker, 'status').resolves({ ...offered, updateAvailable: false })
      const request = sinon.stub(updateHelper, 'requestUpgrade').resolves()
      expect((await call({ version: '1.4.0' })).error).to.be.instanceOf(BadRequestError)
      expect(request.called).to.be.false
    })

    it('refuses when the helper is not set up, or an upgrade is already under way', async () => {
      sinon.stub(updateChecker, 'status').resolves(offered)
      const helper = sinon.stub(updateHelper, 'oneClickUpgrade')
      const request = sinon.stub(updateHelper, 'requestUpgrade').resolves()
      for (const state of [
        { ...ready, available: false },
        { ...ready, requested: true },
        { ...ready, report: { state: 'running' as const, version: '1.4.0', reason: '', updatedAt: '2026-12-20T00:00:00.000Z' } },
      ]) {
        helper.resolves(state)
        expect((await call({ version: '1.4.0' })).error).to.be.instanceOf(ConflictError)
      }
      expect(request.called).to.be.false
    })

    it('answers 409 when another request lands first, and passes other write failures on', async () => {
      sinon.stub(updateChecker, 'status').resolves(offered)
      sinon.stub(updateHelper, 'oneClickUpgrade').resolves(ready)
      const request = sinon.stub(updateHelper, 'requestUpgrade')
      request.rejects(Object.assign(new Error('exists'), { code: 'EEXIST' }))
      expect((await call({ version: '1.4.0' })).error).to.be.instanceOf(ConflictError)
      request.rejects(Object.assign(new Error('read-only'), { code: 'EROFS' }))
      const { error } = await call({ version: '1.4.0' })
      expect(error).to.not.be.instanceOf(ConflictError)
      expect((error as NodeJS.ErrnoException).code).to.equal('EROFS')
    })
  })

  describe('GET /vector-db/memory', () => {
    const report = {
      status: 'insufficient',
      neededBytes: 12 * 1024 ** 3,
      indexBytes: 10 * 1024 ** 3,
      baseBytes: 2 * 1024 ** 3,
      availableBytes: 4 * 1024 ** 3,
      availableSource: 'configured',
      points: 5_000_000,
      nodes: 1,
    }

    function memoryRoute() {
      return router.stack.find(
        (l: any) => l.route && l.route.path === '/vector-db/memory' && l.route.methods.get,
      ).route
    }

    it('authenticates, checks scope and the instance-admin guard before the handler', () => {
      const stack = memoryRoute().stack
      expect(stack).to.have.length(4)
      const next = sinon.stub()
      stack[0].handle({}, {}, next)
      expect(mockAuthMiddleware.authenticate.calledOnce).to.be.true
      expect(next.calledOnce).to.be.true
      // The instance figures are for an instance admin: the edition's platformAdminCheck, not any org admin.
      expect(stack[2].handle).to.equal(platformAdminCheck)
    })

    it('refuses a caller with no account before the report is read', async () => {
      const axiosModule = require('axios')
      const get = sinon.stub(axiosModule, 'get')
      const next = sinon.stub()

      await memoryRoute().stack[2].handle({ headers: {} }, mockRes(), next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0]).to.be.instanceOf(Error)
      expect(get.called).to.be.false
    })

    it('passes the report through and forwards only allowlisted headers', async () => {
      const axiosModule = require('axios')
      const get = sinon.stub(axiosModule, 'get').resolves({ status: 200, data: report })
      const handler = findHandler('/vector-db/memory', 'get')
      const res = mockRes()

      await handler(
        { headers: { authorization: 'Bearer t', cookie: 'session=x' } },
        res,
        sinon.stub(),
      )

      expect(get.firstCall.args[0]).to.equal('http://localhost:8088/health/vector-db/memory')
      expect(get.firstCall.args[1].headers).to.deep.equal({ authorization: 'Bearer t' })
      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal(report)
    })

    it('answers 502 unknown when the connector service fails', async () => {
      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').resolves({ status: 503, data: { status: 'unknown' } })
      const handler = findHandler('/vector-db/memory', 'get')
      const res = mockRes()

      await handler({ headers: {} }, res, sinon.stub())

      expect(res.status.calledWith(502)).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({ status: 'unknown' })
    })

    it('answers 502 unknown when the connector service is unreachable', async () => {
      const axiosModule = require('axios')
      sinon.stub(axiosModule, 'get').rejects(new Error('ECONNREFUSED'))
      const handler = findHandler('/vector-db/memory', 'get')
      const res = mockRes()

      await handler({ headers: {} }, res, sinon.stub())

      expect(res.status.calledWith(502)).to.be.true
    })
  })

  // R41OPS-FU-8: an unauthenticated caller learns whether the app is healthy and the harness ready, nothing more.
  describe('the public answer (R41OPS-FU-8)', () => {
    function routeStack(path: string) {
      const layer = router.stack.find((l: any) => l.route && l.route.path === path && l.route.methods.get)
      return layer.route.stack.map((l: any) => l.handle)
    }

    async function call(path: string, req: any) {
      const res = mockRes(false)
      res.locals = {}
      const [audience, handler] = routeStack(path)
      await new Promise<void>((resolve) => audience(req, res, () => resolve()))
      await handler(req, res, sinon.stub())
      return res.json.firstCall.args[0]
    }

    beforeEach(() => {
      sinon.stub(require('axios'), 'get').resolves({ status: 200, data: { status: 'healthy' } })
    })

    it('GET / without a token answers status and the harness readiness only', async () => {
      const body = await call('/', { headers: {} })
      expect(Object.keys(body).sort()).to.deep.equal(['agentHarness', 'status'])
      expect(body.status).to.equal('healthy')
      expect(body).to.not.have.any.keys('services', 'serviceNames', 'deployment', 'build', 'warnings', 'timestamp')
      expect(JSON.stringify(body)).to.not.match(/neo4j|arango|qdrant|kafka|redis|etcd|mongo|0\.9\.1/i)
    })

    it('keeps the capability state a lane waits on, and drops the harness detail', () => {
      const full: any = {
        status: 'healthy',
        agentHarness: { status: 'available', capabilities: 'settling' },
      }
      expect(publicHealth(full)).to.deep.equal({
        status: 'healthy',
        agentHarness: { status: 'available', capabilities: 'settling' },
      })
      const down: any = {
        status: 'unhealthy',
        agentHarness: { status: 'unavailable', reason: 'preparation_failed', detail: JOURNAL_DETAIL.preparation_failed },
      }
      expect(publicHealth(down)).to.deep.equal({ status: 'unhealthy', agentHarness: { status: 'unavailable' } })
    })

    it('GET /services without a token keeps the product services an installer reads, not the added checks', async () => {
      addServiceHealthCheck({ name: 'sandboxBroker', critical: false, view: () => ({ status: 'ok', detail: 'broker at 10.0.0.5' }) } as any)
      try {
        const body = await call('/services', { headers: {} })
        expect(Object.keys(body).sort()).to.deep.equal(['services', 'status'])
        expect(Object.keys(body.services).sort()).to.deep.equal(['connector', 'docling', 'embedding', 'indexing', 'query'])
        expect(body.services.query).to.equal('healthy')
        expect(JSON.stringify(body)).to.not.include('10.0.0.5')
      } finally {
        clearServiceHealthChecks()
      }
    })

    it('an org admin token gets the full report on both routes', async () => {
      mockAuthMiddleware.authenticate = sinon.stub().callsFake((req: any, _res: any, next: any) => {
        req.user = { userId: 'u1', orgId: 'o1' }
        next()
      })
      const audience = healthAudience(mockAuthMiddleware, async () => true)
      const req: any = { headers: { authorization: 'Bearer admin' } }
      const res: any = { locals: {} }
      await new Promise<void>((resolve) => { void audience(req, res, () => resolve()) })
      expect(res.locals.healthDetail).to.equal(true)
    })

    for (const [label, authenticate, admin] of [
      ['a member', (req: any, _res: any, next: any) => { req.user = { userId: 'u2', orgId: 'o1' }; next() }, false],
      ['a token that does not verify', (_req: any, _res: any, next: any) => next(new Error('invalid signature')), true],
      ['an OAuth token without config:read', (req: any, _res: any, next: any) => { req.user = { userId: 'u1', orgId: 'o1', isOAuth: true, oauthScopes: ['chat:read'] }; next() }, true],
    ] as const) {
      it(`${label} gets the public answer, not an error`, async () => {
        const audience = healthAudience({ authenticate: authenticate } as any, async () => admin)
        const req: any = { headers: { authorization: 'Bearer x' } }
        const res: any = { locals: {} }
        let error: unknown
        await new Promise<void>((resolve) => { void audience(req, res, (e?: unknown) => { error = e; resolve() }) })
        expect(error).to.equal(undefined)
        expect(res.locals.healthDetail).to.equal(false)
      })
    }

    describe('who the storage warning may speak to', () => {
      const admin = (userId = 'u1', orgId = 'o1') =>
        sinon.stub().callsFake((req: any, _res: any, next: any) => {
          req.user = { userId, orgId }
          next()
        })
      const resolve = async (
        headers: Record<string, string>,
        { isAdmin = true, platform = false, env = { PIPESHUB_HARDENED: 'true' } as NodeJS.ProcessEnv, orgId = 'o1' } = {},
      ) => {
        const platformAdmin = (_req: any, _res: any, next: any) =>
          next(platform ? undefined : new Error('Admin org access required'))
        const audience = healthAudience({ authenticate: admin('u1', orgId) } as any, async () => isAdmin, env, platformAdmin as any)
        const req: any = { headers }
        const res: any = { locals: {} }
        await new Promise<void>((done) => { void audience(req, res, () => done()) })
        return res.locals
      }

      it('an instance admin hears about the whole install', async () => {
        const locals = await resolve({ authorization: 'Bearer a' }, { platform: true })
        expect(locals.healthDetail).to.equal(true)
        expect(locals.healthStorageAudience).to.deep.equal({ scope: 'install' })
      })

      it('any other org admin hears about their own org only', async () => {
        const locals = await resolve({ authorization: 'Bearer a' }, { orgId: 'org-7' })
        expect(locals.healthDetail).to.equal(true)
        expect(locals.healthStorageAudience).to.deep.equal({ scope: 'org', orgId: 'org-7' })
      })

      it('a caller with no token, or a member, hears about no org (hardened)', async () => {
        for (const [headers, isAdmin] of [[{}, true], [{ authorization: 'Bearer m' }, false]] as const) {
          const locals = await resolve({ ...headers }, { isAdmin, platform: true })
          expect(locals.healthDetail).to.equal(false)
          expect(locals.healthStorageAudience).to.deep.equal({ scope: 'anonymous' })
        }
      })

      it('on the compatibility profile an anonymous caller gets the full report but hears about no org', async () => {
        const locals = await resolve({}, { env: {}, platform: true })
        expect(locals.healthDetail).to.equal(true)
        expect(locals.healthStorageAudience).to.deep.equal({ scope: 'anonymous' })
      })

      it('on the compatibility profile an anonymous request costs no authentication and no database read', async () => {
        for (const env of [{}, { PIPESHUB_HARDENED: 'true' }] as NodeJS.ProcessEnv[]) {
          const authenticate = sinon.stub().callsFake((_req: any, _res: any, next: any) => next())
          const isAdmin = sinon.stub().resolves(true)
          const platformAdmin = sinon.stub().callsFake((_req: any, _res: any, next: any) => next())
          const audience = healthAudience({ authenticate } as any, isAdmin, env, platformAdmin as any)
          await new Promise<void>((done) => { void audience({ headers: {} } as any, { locals: {} } as any, () => done()) })
          expect(authenticate.called, JSON.stringify(env)).to.equal(false)
          expect(isAdmin.called).to.equal(false)
          expect(platformAdmin.called).to.equal(false)
        }
      })

      it('on the compatibility profile an admin token still says who is asking', async () => {
        expect((await resolve({ authorization: 'Bearer a' }, { env: {}, platform: true })).healthStorageAudience).to.deep.equal({ scope: 'install' })
        expect((await resolve({ authorization: 'Bearer a' }, { env: {}, orgId: 'o9' })).healthStorageAudience).to.deep.equal({ scope: 'org', orgId: 'o9' })
        // a member's token on that profile: the report as before, no org
        const member = await resolve({ authorization: 'Bearer m' }, { env: {}, isAdmin: false })
        expect(member.healthDetail).to.equal(true)
        expect(member.healthStorageAudience).to.deep.equal({ scope: 'anonymous' })
      })

      it('looks up the admin inside the token\'s org, as the database requires, though the middleware\'s binding has ended', async () => {
        // The real middleware binds the org only around its own `next`; an await after it resumes outside.
        const authenticate = (req: any, _res: any, next: any) => {
          req.user = { userId: 'u1', orgId: 'org-7' }
          runWithOrgContext(makeOrgContext({ orgId: 'org-7', userId: 'u1', kind: 'user', source: 'jwt' }), next)
        }
        const orgsSeen: unknown[] = []
        const isAdmin = async () => {
          orgsSeen.push(currentOrgContext().orgId)
          return true
        }
        const platformAdmin = (_req: any, _res: any, next: any) => {
          orgsSeen.push(currentOrgContext().orgId)
          next(new Error('Admin org access required'))
        }
        const audience = healthAudience({ authenticate } as any, isAdmin, { PIPESHUB_HARDENED: 'true' }, platformAdmin as any)
        const res: any = { locals: {} }
        await new Promise<void>((done) => { void audience({ headers: { authorization: 'Bearer a' } } as any, res, () => done()) })
        expect(orgsSeen).to.deep.equal(['org-7', 'org-7'])
        expect(res.locals.healthDetail).to.equal(true)
        expect(res.locals.healthStorageAudience).to.deep.equal({ scope: 'org', orgId: 'org-7' })
      })

      describe('the report', () => {
        const seen: unknown[] = []
        beforeEach(() => {
          seen.length = 0
          setStorageReplicaProblemReader(async (_kv, _env, audience) => {
            seen.push(audience)
            return 'a warning'
          })
        })
        afterEach(() => {
          setStorageReplicaProblemReader()
        })

        const report = async (locals: Record<string, unknown>) => {
          const res = mockRes()
          res.locals = locals
          await findHandler('/', 'get')({}, res, sinon.stub())
          return res.json.firstCall.args[0]
        }

        it('asks the reader for the caller\'s audience, and only when the full report is returned', async () => {
          const org = { scope: 'org', orgId: 'o1' }
          expect((await report({ healthDetail: true, healthStorageAudience: org })).warnings).to.deep.equal(['a warning'])
          expect(seen).to.deep.equal([org])
        })

        it('does not read the storage settings for a probe or any caller who gets the public report', async () => {
          const body = await report({ healthDetail: false, healthStorageAudience: { scope: 'install' } })
          expect(body.warnings).to.equal(undefined)
          expect(seen).to.deep.equal([])
        })

        it('treats a response with no audience as anonymous', async () => {
          await report({ healthDetail: true })
          expect(seen).to.deep.equal([{ scope: 'anonymous' }])
        })

        it('still answers when a replacement reader throws before it returns a promise', async () => {
          setStorageReplicaProblemReader(() => {
            throw new Error('the reader failed')
          })
          const res = mockRes()
          res.locals = { healthDetail: true, healthStorageAudience: { scope: 'install' } }
          const next = sinon.stub()
          await findHandler('/', 'get')({}, res, next)
          expect(next.called).to.equal(false)
          expect(res.status.calledWith(200)).to.equal(true)
          expect(res.json.calledOnce).to.equal(true)
        })
      })
    })

    it('R51-COMPAT: on the compatibility profile every caller gets the full report, as before ADR-WEB-01 D8', async () => {
      const authenticate = (_req: any, _res: any, next: any) => next(new Error('must not be asked'))
      const audience = healthAudience({ authenticate } as any, async () => false, {})
      for (const headers of [{}, { authorization: 'Bearer member' }]) {
        const req: any = { headers }
        const res: any = { locals: {} }
        await new Promise<void>((resolve) => { void audience(req, res, () => resolve()) })
        expect(res.locals.healthDetail).to.equal(true)
      }
    })

    it('publicServicesHealth never passes an unknown service name or a detail through', () => {
      expect(
        publicServicesHealth({ status: 'healthy', services: { query: 'healthy', harnessJournal: 'healthy' } }),
      ).to.deep.equal({ status: 'healthy', services: { query: 'healthy' } })
    })
  })
})
