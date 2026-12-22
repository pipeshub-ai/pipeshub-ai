import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import express from 'express'
import fs from 'fs'
import http from 'http'
import os from 'os'
import path from 'path'
import type { AddressInfo } from 'net'
import type { NextFunction, Request, RequestHandler, Response } from 'express'
import { Container } from 'inversify'
import { ConfigurationManagerContainer } from '../../../src/modules/configuration_manager/container/cm_container'
import { EncryptionService } from '../../../src/libs/encryptor/encryptor'
import { ErrorMiddleware } from '../../../src/libs/middlewares/error.middleware'
import { PluginHost } from '../../../src/libs/plugins'
import * as capabilities from '../../../src/libs/plugins/capabilities'
import { KeyValueStoreService } from '../../../src/libs/services/keyValueStore.service'
import { ApiDocsService } from '../../../src/modules/api-docs/docs.service'
import { loadConfigurationManagerConfig } from '../../../src/modules/configuration_manager/config/config'
import * as cmConfig from '../../../src/modules/configuration_manager/config/config'
import { configPaths } from '../../../src/modules/configuration_manager/paths/paths'
import { createConfigurationManagerRouter } from '../../../src/modules/configuration_manager/routes/cm_routes'
import { buildConfig } from '../../modules/tokens_manager/routes/connectors-http-harness'
import { DATA_COLLECTION_ROUTER_SPEC, identityControlViolations, routeChains } from '../../helpers/session-only-routes'
import * as userAdminService from '../../../src/modules/user_management/services/user-admin.service'
import telemetryPlugin from '../../../src/plugins/telemetry'
import {
  createDataCollectionRouter,
  DATA_COLLECTION_MOUNT_PATH,
  resetDataCollectionRouterFactory,
  serveDataCollectionSettingsWith,
} from '../../../src/plugins/telemetry/settings/data-collection.routes'
import * as collectionSetting from '../../../src/plugins/telemetry/collection-setting'
import * as refresh from '../../../src/plugins/telemetry/metrics.refresh.service'
import * as service from '../../../src/plugins/telemetry-push/telemetry.service'

// The Data Collection routes over HTTP, as the application mounts them: a build with the usage telemetry
// plug-in has its router in front of the configuration routes; a build without it has the configuration
// routes only, which keep the read and leave the rest to the 404.

const ORG = '64c000000000000000000d01'
const ADMIN = '64c0000000000000000000d1'

class MemoryKvStore {
  values = new Map<string, string>()
  async get<T>(key: string): Promise<T | null> {
    return (this.values.get(key) ?? null) as T | null
  }
  async set(key: string, value: string): Promise<void> {
    this.values.set(key, value)
  }
  async compareAndSet<T>(key: string, expected: T | null, next: T): Promise<boolean> {
    if ((this.values.get(key) ?? null) !== expected) return false
    this.values.set(key, next as unknown as string)
    return true
  }
  async delete(key: string): Promise<void> {
    this.values.delete(key)
  }
}

const signedIn: RequestHandler = (req: Request, _res: Response, next: NextFunction) => {
  ;(req as any).user = { userId: ADMIN, orgId: ORG, email: 'ada.admin@acme.test', fullName: 'Ada Admin' }
  next()
}

const producer = () => ({ start: sinon.stub().resolves(), publishEvent: sinon.stub().resolves(), stop: sinon.stub().resolves() })

function routerContainer(kv: MemoryKvStore): Container {
  const container = new Container()
  container.bind('KeyValueStoreService').toConstantValue(kv)
  container.bind('AppConfig').toConstantValue(buildConfig('http://127.0.0.1:9'))
  container.bind('EntitiesEventProducer').toConstantValue(producer())
  container.bind('AiConfigEventProducer').toConstantValue(producer())
  container.bind('SyncEventProducer').toConstantValue(producer())
  container.bind('ConfigService').toConstantValue({})
  container.bind('AuthMiddleware').toConstantValue({ authenticate: signedIn, scopedTokenValidator: () => signedIn })
  return container
}

interface Served {
  send(method: string, path: string, body?: unknown): Promise<{ status: number; body: any; cacheControl: string | null }>
  close(): Promise<void>
}

async function serve(container: Container, withPlugin: boolean): Promise<Served> {
  const app = express()
  app.use(express.json())
  if (withPlugin) app.use(DATA_COLLECTION_MOUNT_PATH, createDataCollectionRouter(container))
  app.use('/api/v1/configurationManager', createConfigurationManagerRouter(container))
  app.use(ErrorMiddleware.handleError())
  const server = await new Promise<http.Server>((resolve) => {
    const listening = app.listen(0, '127.0.0.1', () => resolve(listening))
  })
  const origin = `http://127.0.0.1:${(server.address() as AddressInfo).port}`
  return {
    async send(method, path, body) {
      const res = await fetch(`${origin}/api/v1/configurationManager${path}`, {
        method,
        headers: body === undefined ? {} : { 'content-type': 'application/json' },
        body: body === undefined ? undefined : JSON.stringify(body),
      })
      const text = await res.text()
      let parsed: unknown = text
      try {
        parsed = JSON.parse(text)
      } catch {
        // Express's own 404 page is HTML.
      }
      return { status: res.status, body: parsed, cacheControl: res.headers.get('cache-control') }
    },
    async close() {
      server.closeAllConnections()
      await new Promise<void>((resolve) => server.close(() => resolve()))
    },
  }
}

const cipher = () => {
  const cfg = loadConfigurationManagerConfig()
  return EncryptionService.getInstance(cfg.algorithm, cfg.secretKey)
}
const stored = (kv: MemoryKvStore): Record<string, unknown> =>
  JSON.parse(cipher().decrypt(kv.values.get(configPaths.metricsCollection)!))

const WRITES: Array<[string, string, unknown]> = [
  ['PUT', '/metricsCollection/toggle', { enableMetricCollection: true }],
  ['POST', '/internal/metricsCollection/toggle', { enableMetricCollection: true }],
  ['PATCH', '/metricsCollection/pushInterval', { pushIntervalMs: 60000 }],
  ['PATCH', '/metricsCollection/serverUrl', { serverUrl: 'https://metrics.acme.test/push' }],
]

describe('Data Collection settings routes', function () {
  this.timeout(30000)
  let kv: MemoryKvStore
  let served: Served | undefined
  const savedSecretKey = process.env.SECRET_KEY

  // The cipher is a process-wide singleton; another suite in the same worker may
  // have built it with other settings, so this suite builds its own and puts the
  // earlier one back afterwards.
  const cipherSlot = EncryptionService as unknown as { instance?: unknown }
  let priorInstance: unknown

  before(() => {
    process.env.SECRET_KEY = process.env.SECRET_KEY || 'b38198beda1f029bb69bcae4b605266eaff37f11f4192377c2e4b1bda4627edb'
    priorInstance = cipherSlot.instance
    cipherSlot.instance = undefined
  })
  after(() => {
    cipherSlot.instance = priorInstance
    if (savedSecretKey === undefined) delete process.env.SECRET_KEY
    else process.env.SECRET_KEY = savedSecretKey
  })
  beforeEach(() => {
    kv = new MemoryKvStore()
    sinon.stub(userAdminService, 'isUserOrgAdmin').resolves(true)
  })
  afterEach(async () => {
    await served?.close()
    served = undefined
    sinon.restore()
  })

  describe('a build with the usage telemetry plug-in', () => {
    beforeEach(async () => {
      sinon.stub(capabilities, 'getCapability').returns({ isActive: () => true } as never)
      served = await serve(routerContainer(kv), true)
    })

    it('stores the switch, the push interval and the collector address, and reads them back', async () => {
      expect((await served!.send('PUT', '/metricsCollection/toggle', { enableMetricCollection: true })).status).to.equal(200)
      expect((await served!.send('PATCH', '/metricsCollection/pushInterval', { pushIntervalMs: 60000 })).status).to.equal(200)
      expect((await served!.send('PATCH', '/metricsCollection/serverUrl', { serverUrl: 'https://metrics.acme.test/push' })).status).to.equal(200)
      expect(stored(kv)).to.deep.equal({
        enableMetricCollection: 'true',
        pushIntervalMs: '60000',
        serverUrl: 'https://metrics.acme.test/push',
      })
      const read = await served!.send('GET', '/metricsCollection')
      expect(read.status).to.equal(200)
      expect(read.body).to.deep.equal(stored(kv))
    })

    it('never answers the install secret the usage sender stored', async () => {
      kv.values.set(
        configPaths.metricsCollection,
        cipher().encrypt(JSON.stringify({ enableMetricCollection: 'true', installSecret: 's3cr3t-value' })),
      )
      const read = await served!.send('GET', '/metricsCollection')
      expect(read.status).to.equal(200)
      expect(read.body).to.deep.equal({ enableMetricCollection: 'true' })
    })

    it('answers the switch as the usage sender reads it, and leaves what was stored', async () => {
      const cases: Array<[unknown, string]> = [
        [undefined, 'true'], ['', 'true'], [true, 'true'], [false, 'false'], ['TRUE', 'true'], ['no', 'false'], [1, 'false'],
      ]
      for (const [value, shown] of cases) {
        const sealed = cipher().encrypt(JSON.stringify(value === undefined ? {} : { enableMetricCollection: value }))
        kv.values.set(configPaths.metricsCollection, sealed)
        const read = await served!.send('GET', '/metricsCollection')
        expect(read.status, `stored ${JSON.stringify(value)}`).to.equal(200)
        expect(read.body, `stored ${JSON.stringify(value)}`).to.deep.equal({ enableMetricCollection: shown })
        expect(kv.values.get(configPaths.metricsCollection), `stored ${JSON.stringify(value)}`).to.equal(sealed)
      }
    })

    it('lets a service switch collection off through the internal route', async () => {
      const r = await served!.send('POST', '/internal/metricsCollection/toggle', { enableMetricCollection: false })
      expect(r.status).to.equal(200)
      expect(stored(kv)).to.deep.equal({ enableMetricCollection: 'false' })
    })

    it('refuses a write that fails validation', async () => {
      expect((await served!.send('PATCH', '/metricsCollection/serverUrl', { serverUrl: 'not a url' })).status).to.equal(400)
      expect(kv.values.has(configPaths.metricsCollection)).to.equal(false)
    })

    it('answers 503 for a stored value it cannot read, and no write replaces it', async () => {
      const unreadable = `${'0a'.repeat(12)}:${'0b'.repeat(8)}:${'0c'.repeat(16)}`
      kv.values.set(configPaths.metricsCollection, unreadable)
      for (const [method, path, body] of [['GET', '/metricsCollection', undefined], ...WRITES] as const) {
        const r = await served!.send(method, path, body)
        expect(r.status, `${method} ${path}`).to.equal(503)
        expect(JSON.stringify(r.body)).to.not.include(unreadable)
        expect(kv.values.get(configPaths.metricsCollection), `${method} ${path}`).to.equal(unreadable)
      }
    })

    it('keeps a field another request stored between the read and the write', async () => {
      const seal = (value: unknown) => cipher().encrypt(JSON.stringify(value))
      kv.values.set(configPaths.metricsCollection, seal({ enableMetricCollection: 'true' }))
      const swap = kv.compareAndSet.bind(kv)
      let raced = false
      kv.compareAndSet = async (key, expected, next) => {
        if (!raced) {
          raced = true
          kv.values.set(key, seal({ enableMetricCollection: 'true', serverUrl: 'https://metrics.acme.test/push' }))
        }
        return swap(key, expected, next)
      }
      expect((await served!.send('PATCH', '/metricsCollection/pushInterval', { pushIntervalMs: 60000 })).status).to.equal(200)
      expect(stored(kv)).to.deep.equal({
        enableMetricCollection: 'true', serverUrl: 'https://metrics.acme.test/push', pushIntervalMs: '60000',
      })
    })

    it('lets no cache keep an answer', async () => {
      for (const [method, path, body] of [['GET', '/metricsCollection', undefined], ...WRITES] as const) {
        expect((await served!.send(method, path, body)).cacheControl, `${method} ${path}`).to.equal('no-store')
      }
    })
  })

  it('takes an interactive session only on the collector address write, as the identity-control class requires', () => {
    expect(
      identityControlViolations(
        routeChains(createDataCollectionRouter(routerContainer(kv))),
        DATA_COLLECTION_ROUTER_SPEC,
        signedIn,
      ),
    ).to.deep.equal([])
  })

  describe('a build without it', () => {
    beforeEach(async () => {
      served = await serve(routerContainer(kv), false)
    })

    it('answers the read with "nothing is collected", whatever was stored', async () => {
      kv.values.set(
        configPaths.metricsCollection,
        cipher().encrypt(JSON.stringify({ enableMetricCollection: 'true', serverUrl: 'https://metrics.acme.test/push' })),
      )
      const r = await served!.send('GET', '/metricsCollection')
      expect(r.status).to.equal(200)
      expect(r.body).to.deep.equal({ enableMetricCollection: 'false' })
      expect(r.cacheControl).to.equal('no-store')
    })

    for (const [method, path, body] of WRITES) {
      it(`answers ${method} ${path} 404 and stores nothing`, async () => {
        const r = await served!.send(method, path, body)
        expect(r.status).to.equal(404)
        expect(kv.values.has(configPaths.metricsCollection)).to.equal(false)
      })
    }
  })
})

describe('telemetry plug-in: the Data Collection routes', function () {
  // The API reference cases load and parse the whole published spec, twice under a busy parallel run.
  this.timeout(60_000)
  let host: PluginHost
  const saved = process.env.TELEMETRY_COLLECTION_FLAG

  beforeEach(() => {
    host = new PluginHost()
    sinon.stub(cmConfig, 'loadConfigurationManagerConfig').returns({} as never)
    sinon.stub(KeyValueStoreService, 'getInstance').returns({ kv: true } as never)
    // The push plug-in is not loaded here; its stand-in, the stored-setting watcher, would change the process's consent.
    sinon.stub(collectionSetting, 'watchStoredCollectionSetting')
    sinon.stub(service, 'startTelemetry')
    sinon.stub(refresh, 'startOrgMetricsRefresh')
  })
  afterEach(() => {
    host.reset()
    sinon.restore()
    resetDataCollectionRouterFactory()
    ApiDocsService.clearSpecOverlays()
    if (saved === undefined) delete process.env.TELEMETRY_COLLECTION_FLAG
    else process.env.TELEMETRY_COLLECTION_FLAG = saved
  })

  for (const flag of ['true', 'false']) {
    it(`mounts them beside the configuration routes with collection ${flag === 'true' ? 'on' : 'off'}`, async () => {
      process.env.TELEMETRY_COLLECTION_FLAG = flag
      await host.load([telemetryPlugin])
      expect(host.httpRouters().map((r) => r.path)).to.deep.equal([DATA_COLLECTION_MOUNT_PATH])
    })
  }

  it('builds them at start from the configuration container, with the factory another plug-in gave', async () => {
    const container = new Container()
    sinon.stub(ConfigurationManagerContainer, 'getInstance').returns(container)
    const built = express.Router()
    const factory = sinon.stub().returns(built)
    serveDataCollectionSettingsWith(factory)
    await host.load([telemetryPlugin])
    expect(factory.called, 'not at registration').to.equal(false)
    expect(await host.start()).to.deep.equal([])
    expect(factory.calledOnceWithExactly(container)).to.equal(true)
    const mounted = host.httpRouters()[0]!.router as unknown as { stack: Array<{ handle: unknown }> }
    expect(mounted.stack.map((layer) => layer.handle)).to.include(built)
  })

  it('leaves them unserved, without failing the start, when the configuration container is missing', async () => {
    sinon.stub(ConfigurationManagerContainer, 'getInstance').throws(new Error('Service container not initialized'))
    await host.load([telemetryPlugin])
    expect(await host.start()).to.deep.equal([])
    const mounted = host.httpRouters()[0]!.router as unknown as { stack: unknown[] }
    expect(mounted.stack).to.deep.equal([])
  })

  for (const order of ['before', 'after'] as const) {
    it(`merges the API reference of a plug-in that serves the routes its own way, registered ${order} this one, in place of this one's`, async () => {
      const logger: any = { info: sinon.stub(), warn: sinon.stub(), error: sinon.stub(), debug: sinon.stub() }
      const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'dc-overlay-'))
      const own = path.join(dir, 'openapi-overlay.yaml')
      fs.writeFileSync(
        own,
        ['paths:', '  /configurationManager/metricsCollection/toggle:', '    put:', '      summary: Own toggle'].join('\n'),
      )
      const other = { name: 'other', register: () => serveDataCollectionSettingsWith(createDataCollectionRouter, { apiReference: own }) }
      try {
        await host.load(order === 'before' ? [other, telemetryPlugin] : [telemetryPlugin, other])
        const docs = new ApiDocsService(logger)
        await docs.initialize()
        const merged = docs.getCombinedSpec() as any
        expect(merged.paths['/configurationManager/metricsCollection/toggle'].put.summary).to.equal('Own toggle')
        expect(merged.paths['/configurationManager/metricsCollection/serverUrl'], 'this plug-in\'s overlay is not merged').to.equal(undefined)
      } finally {
        fs.rmSync(dir, { recursive: true, force: true })
      }
    })
  }

  it('adds their API reference; without the plug-in the reference keeps only the read', async () => {
    const logger: any = { info: sinon.stub(), warn: sinon.stub(), error: sinon.stub(), debug: sinon.stub() }
    const spec = async (): Promise<any> => {
      const docs = new ApiDocsService(logger)
      await docs.initialize()
      return docs.getCombinedSpec()
    }
    const moved = [
      '/configurationManager/metricsCollection/toggle',
      '/configurationManager/metricsCollection/pushInterval',
      '/configurationManager/metricsCollection/serverUrl',
    ]
    const readSchema = (s: any) =>
      s.paths['/configurationManager/metricsCollection'].get.responses['200'].content['application/json'].schema.$ref

    const without = await spec()
    for (const path of moved) expect(without.paths[path], path).to.equal(undefined)
    expect(readSchema(without)).to.equal('#/components/schemas/DataCollectionStatus')
    expect(without.components.schemas.MetricsCollectionConfig).to.equal(undefined)

    await host.load([telemetryPlugin])
    const withPlugin = await spec()
    for (const path of moved) expect(withPlugin.paths[path], path).to.not.equal(undefined)
    expect(readSchema(withPlugin)).to.equal('#/components/schemas/MetricsCollectionConfig')
    expect(withPlugin.components.schemas.MetricsCollectionConfig.properties).to.have.keys(
      'enableMetricCollection', 'pushIntervalMs', 'serverUrl', 'apiKey', 'installId', 'appVersion',
    )
  })
})
