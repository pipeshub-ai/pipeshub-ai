/**
 * The AI mode on the real key-value stores, through the real configuration router and KeyValueStoreService:
 * a change is one compare-and-set pinned to the previewed document, a write that lands first is never overwritten,
 * and every other writer keeps the stored mode.
 *
 * Environment (each store's suite runs when its variable is set):
 *   REDIS_IT_URL        redis://host:port
 *   PG_RUNTIME_TEST_URL the node login of a migrated database (scripts/prepare_pg_test_db.sh, PG_RUNTIME_ROLE=node)
 *   ETCD_IT_URL         http://host:port
 * Locally a store without its variable is skipped. With CI=true a missing variable fails the run: a green CI run
 * with a store skipped would have tested nothing on it.
 */
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { randomBytes } from 'node:crypto'
import { KeyValueStoreService } from '../../../src/libs/services/keyValueStore.service'
import { configurePg } from '../../../src/libs/db'
import { loadConfigurationManagerConfig } from '../../../src/modules/configuration_manager/config/config'
import { configPaths } from '../../../src/modules/configuration_manager/paths/paths'
import { EventType } from '../../../src/modules/configuration_manager/services/kafka_events.service'
import * as userAdminService from '../../../src/modules/user_management/services/user-admin.service'
import * as orgUtils from '../../../src/modules/user_management/utils/org.utils'
import { registerAppUpstreams } from '../../../src/modules/tokens_manager/config/config'
import { registerUpstreams } from '../../../src/libs/http/upstream-call'
import { FakeBackend, buildConfig } from '../tokens_manager/routes/connectors-http-harness'
import { call, cloudLlm, decrypt, encrypt, localEntry, serve, sseEvents, type Served } from './support/ai-mode-http'

const HEALTH = '/api/v1/health-check/llm'
const SEED = () => ({
  llm: [cloudLlm('mk-cloud', true), localEntry('mk-local')],
  embedding: [],
  modelRoles: { indexing: { modelType: 'llm', modelKey: 'mk-cloud' } },
})

interface Store {
  /** Environment the configuration manager reads to open this store. */
  env: Record<string, string>
  close?: () => Promise<void>
}

function describeStore(name: string, variable: string, open: (raw: string) => Store): void {
  const raw = process.env[variable]
  if (!raw && process.env.CI === 'true') {
    throw new Error(`${variable} must be set in CI for the AI mode ${name} itest`)
  }
  ;(raw ? describe : describe.skip)(`AI mode on the ${name} key-value store`, function () {
    this.timeout(120_000)
    const backend = new FakeBackend()
    const saved: Record<string, string | undefined> = {}
    let store: Store
    let kvs: KeyValueStoreService
    let s: Served

    before(async () => {
      store = open(raw!)
      const env = { SECRET_KEY: process.env.SECRET_KEY || randomBytes(32).toString('hex'), PIPESHUB_PRIVATE_AI_MODES: 'true', ...store.env }
      for (const [key, value] of Object.entries(env)) {
        saved[key] = process.env[key]
        process.env[key] = value
      }
      // Saved like the keys above, so the deployment floor the process started with comes back after the suite.
      saved.PIPESHUB_AI_MODE = process.env.PIPESHUB_AI_MODE
      delete process.env.PIPESHUB_AI_MODE
      // A store of its own, not the process singleton another suite may hold open on another backend.
      kvs = new (KeyValueStoreService as unknown as new (c: unknown) => KeyValueStoreService)(loadConfigurationManagerConfig())
      await kvs.connect()
      await backend.start()
    })
    after(async () => {
      await kvs?.delete(configPaths.aiModels).catch(() => undefined)
      await kvs?.disconnect().catch(() => undefined)
      await store?.close?.()
      await backend.stop()
      for (const [key, value] of Object.entries(saved)) {
        if (value === undefined) delete process.env[key]
        else process.env[key] = value
      }
    })
    beforeEach(async () => {
      backend.reset()
      registerAppUpstreams(buildConfig(backend.url))
      backend.on('POST', HEALTH, { status: 200, body: { status: 'healthy' } })
      backend.on('POST', '/api/v1/llm-health-check', { status: 200, body: { status: 'healthy' } })
      sinon.stub(userAdminService, 'isUserOrgAdmin').resolves(true)
      sinon.stub(orgUtils, 'findActiveOrgById').resolves({ accountType: 'business' } as never)
      // A fresh seed each test: set() creates a secret-bearing key but never overwrites one.
      await kvs.delete(configPaths.aiModels)
      await kvs.set(configPaths.aiModels, encrypt(SEED()))
      s = await serve(kvs, backend.url)
    })
    afterEach(async () => {
      await s.close()
      registerUpstreams({})
      sinon.restore()
    })

    const stored = async () => decrypt((await kvs.get<string>(configPaths.aiModels))!)
    const preview = async (mode: string) => {
      const r = await call(s, 'POST', '/ai-mode/preview', { mode, overrides: {}, contractVersion: 1 })
      expect(r.status, r.text).to.equal(200)
      return r.json
    }
    const put = (mode: string, confirmDiffHash: string) =>
      call(s, 'PUT', '/ai-mode', { mode, overrides: {}, contractVersion: 1, confirmDiffHash })

    it('applies a confirmed preview in one write, and a repeat is a no-op', async () => {
      const p = await preview('cpu')
      const r = await put('cpu', p.diffHash)
      const events = sseEvents(r.text)
      expect(events[events.length - 1]!.event, r.text).to.equal('done')
      expect(events[events.length - 1]!.data.changed).to.equal(true)
      const doc = await stored()
      expect(doc.aiMode).to.deep.include({ mode: 'cpu', overrides: {}, contractVersion: 1 })
      expect(doc.modelRoles.indexing.modelKey).to.equal('mk-local')
      expect(doc.llm.find((m: { modelKey: string }) => m.modelKey === 'mk-local').isDefault).to.equal(true)
      expect(s.aiEvents.publishEvent.getCalls().map((c) => c.args[0].eventType)).to.deep.equal([EventType.LLMConfiguredEvent])
      const again = await put('cpu', 'sha256:anything')
      expect(sseEvents(again.text).map((e) => [e.event, e.data.changed])).to.deep.equal([['done', false]])
    })

    it('never overwrites a write that landed during the checks', async () => {
      const p = await preview('cpu')
      const concurrent = { ...SEED(), llm: [...SEED().llm, localEntry('mk-added')] }
      // The check answers only once the competing write has committed, so the save always comes after it.
      backend.on('POST', HEALTH, async () => {
        // As another writer on this build writes: a compare-and-set on the bytes it read.
        const raw = await kvs.get<string>(configPaths.aiModels)
        expect(await kvs.compareAndSet<string>(configPaths.aiModels, raw, encrypt(concurrent))).to.equal(true)
        return { status: 200, body: {} }
      })
      const r = await put('cpu', p.diffHash)
      const events = sseEvents(r.text)
      expect(events[events.length - 1], r.text).to.deep.equal({ event: 'error', data: { code: 'AI_MODE_DIFF_CHANGED' } })
      const doc = await stored()
      expect(doc.aiMode).to.equal(undefined)
      expect(doc.llm.map((m: { modelKey: string }) => m.modelKey)).to.include('mk-added')
    })

    it('keeps the stored mode through the other writers', async () => {
      await put('cpu', (await preview('cpu')).diffHash)
      const mode = (await stored()).aiMode
      const roles = await call(s, 'PUT', '/ai-models/roles', { roles: { indexing: { modelType: 'llm', modelKey: 'mk-cloud' } } })
      expect(roles.status, roles.text).to.equal(200)
      const bulk = await call(s, 'POST', '/aiModelsConfig', { llm: [{ provider: 'ollama', configuration: { model: 'phi4', endpoint: 'http://ollama.internal:11434' }, locality: 'local' }] })
      expect(bulk.status, bulk.text).to.equal(200)
      const doc = await stored()
      expect(doc.aiMode).to.deep.equal(mode)
      expect(doc.modelRoles).to.deep.equal({ indexing: { modelType: 'llm', modelKey: 'mk-cloud' } })
      expect(doc.llm[0].locality).to.equal('local')
    })

    it('saves a mode on a store that has no AI model settings yet', async () => {
      await kvs.delete(configPaths.aiModels)
      const body = { mode: 'cloud', overrides: { 'indexing.classify': false }, contractVersion: 1 }
      const p = await call(s, 'POST', '/ai-mode/preview', body)
      expect(p.json.docDigest, p.text).to.equal('sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855')
      const r = await call(s, 'PUT', '/ai-mode', { ...body, confirmDiffHash: p.json.diffHash })
      expect(sseEvents(r.text).pop()!.data, r.text).to.include({ changed: true, mode: 'cloud' })
      expect((await stored()).aiMode).to.deep.include({ mode: 'cloud', overrides: { 'indexing.classify': false } })
    })
  })
}

describeStore('Redis', 'REDIS_IT_URL', (raw) => {
  const url = new URL(raw)
  return {
    env: {
      KV_STORE_TYPE: 'redis',
      REDIS_HOST: url.hostname,
      REDIS_PORT: url.port || '6379',
      REDIS_KV_PREFIX: `pxh_aimode:${randomBytes(4).toString('hex')}:kv:`,
    },
  }
})

describeStore('PostgreSQL', 'PG_RUNTIME_TEST_URL', (raw) => ({
  env: { KV_STORE_TYPE: 'postgres', PG_NODE_URL: raw, PG_LISTEN_URL: raw, PG_POOLER: 'none' },
  close: async () => {
    configurePg(undefined)
  },
}))

describeStore('etcd', 'ETCD_IT_URL', (raw) => {
  const url = new URL(raw)
  return { env: { KV_STORE_TYPE: 'etcd3', ETCD_HOST: `${url.protocol}//${url.hostname}`, ETCD_PORT: url.port || '2379' } }
})
