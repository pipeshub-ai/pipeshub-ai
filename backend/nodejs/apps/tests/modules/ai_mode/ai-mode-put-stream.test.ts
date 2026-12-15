import { EventEmitter } from 'events'
import { expect } from 'chai'
import sinon from 'sinon'
import * as userAdminService from '../../../src/modules/user_management/services/user-admin.service'
import { registerAppUpstreams } from '../../../src/modules/tokens_manager/config/config'
import { registerUpstreams } from '../../../src/libs/http/upstream-call'
import { configPaths } from '../../../src/modules/configuration_manager/paths/paths'
import { EventType } from '../../../src/modules/configuration_manager/services/kafka_events.service'
import * as health from '../../../src/modules/configuration_manager/utils/ai-model-health'
import { KEEP_ALIVE_MS, updateAiMode } from '../../../src/modules/ai_mode/ai-mode.controller'
import { computeDiff, diffHash, docDigest } from '../../../src/modules/ai_mode/preview'
import * as edition from '../../../src/edition'
import { makeOrgContext, runWithOrgContext } from '../../../src/libs/context/orgContext'
import { getAiMode } from '../../../src/modules/ai_mode/ai-mode.controller'
import { envGuard } from '../../helpers/env-guard'
import { captureLogRecords, newRequestId, recordsOf, type LogRecord } from '../../helpers/log-capture'
import { FakeBackend, buildConfig } from '../tokens_manager/routes/connectors-http-harness'
import {
  ADMIN,
  MemoryKvStore,
  call,
  cloudLlm,
  decrypt,
  encrypt,
  localEntry,
  seedModels,
  serve,
  sseEvents,
  storedModels,
  withSecretKey,
  type Served,
} from './support/ai-mode-http'

// PUT /ai-mode answers a refusal or a no-op before anything happens, and otherwise streams the change: the targets
// are health-checked, the change is one compare-and-set pinned to the previewed document, and the LLM consumers are
// told. Nothing is written when a check fails, the document moved, or the client left before the save.

const HEALTH = '/api/v1/health-check/llm'
const SEED = () => ({
  llm: [cloudLlm('mk-cloud', true), localEntry('mk-local')],
  embedding: [],
  modelRoles: { indexing: { modelType: 'llm', modelKey: 'mk-cloud' } },
})

describe('PUT /ai-mode: the change stream', function () {
  this.timeout(30000)
  withSecretKey()
  const env = envGuard()
  const backend = new FakeBackend()
  let kv: MemoryKvStore
  let s: Served

  before(() => backend.start())
  after(() => backend.stop())
  beforeEach(async () => {
    env.snapshot()
    process.env.PIPESHUB_PRIVATE_AI_MODES = 'true'
    delete process.env.PIPESHUB_AI_MODE
    delete process.env.AI_MODE_HEALTH_TIMEOUT_MS
    backend.reset()
    registerAppUpstreams(buildConfig(backend.url))
    backend.on('POST', HEALTH, { status: 200, body: { status: 'healthy' } })
    sinon.stub(userAdminService, 'isUserOrgAdmin').resolves(true)
    kv = new MemoryKvStore()
    seedModels(kv, SEED())
    s = await serve(kv, backend.url)
  })
  afterEach(async () => {
    await s.close()
    registerUpstreams({})
    sinon.restore()
    env.restore()
  })

  const preview = async (mode: string, overrides: Record<string, unknown> = {}) => {
    const r = await call(s, 'POST', '/ai-mode/preview', { mode, overrides, contractVersion: 1 })
    expect(r.status, r.text).to.equal(200)
    return r.json
  }
  const put = (mode: string, confirmDiffHash: string, overrides: Record<string, unknown> = {}) =>
    call(s, 'PUT', '/ai-mode', { mode, overrides, contractVersion: 1, confirmDiffHash })
  const published = () => s.aiEvents.publishEvent.getCalls().map((c) => c.args[0].eventType)

  describe('the embedder PipesHub runs itself', () => {
    // The default embedder (and the huggingFace and sentenceTransformers ones) runs in PipesHub's own embedding
    // server, so it is local with no mark while that server's address is private, whatever endpoint the entry names:
    // their clients never read it.
    const DEFAULT_EMBEDDER = { modelKey: 'emb-default', provider: 'default', isDefault: true, isMultimodal: false, configuration: { model: 'default' } }
    for (const mode of ['cpu', 'gpu_small', 'gpu_large']) {
      it(`is accepted under ${mode}: the preview and the change go through and the embedder stays`, async () => {
        delete process.env.EMBEDDING_SERVER_URL
        seedModels(kv, { ...SEED(), embedding: [DEFAULT_EMBEDDER] })
        const p = await preview(mode)
        const r = await put(mode, p.diffHash)
        expect(r.status, r.text).to.equal(200)
        const events = sseEvents(r.text)
        expect(events.at(-1)!.event, r.text).to.equal('done')
        const doc = storedModels(kv)
        expect(doc.aiMode.mode).to.equal(mode)
        expect(doc.embedding).to.deep.equal([DEFAULT_EMBEDDER])
      })
    }
    for (const provider of ['huggingFace', 'sentenceTransformers']) {
      it(`judges the ${provider} embedder by the embedding server, not by an endpoint its client never reads`, async () => {
        const embedder = { ...DEFAULT_EMBEDDER, provider, configuration: { model: 'bge', endpoint: 'http://10.1.2.3:8000/v1' }, locality: 'local' }
        seedModels(kv, { ...SEED(), embedding: [embedder] })
        process.env.EMBEDDING_SERVER_URL = 'https://embeddings.example.com'
        const refused = await call(s, 'POST', '/ai-mode/preview', { mode: 'cpu', overrides: {}, contractVersion: 1 })
        expect(refused.status, refused.text).to.equal(409)
        expect(refused.json.error.details.reasons).to.deep.equal(['EMBEDDING_NOT_LOCAL'])
        process.env.EMBEDDING_SERVER_URL = 'http://embedding-server:8002'
        seedModels(kv, { ...SEED(), embedding: [{ ...embedder, configuration: { model: 'bge', endpoint: 'https://models.example.com/v1' } }] })
        await preview('cpu')
      })
    }
  })

  for (const [key, value] of [['reasoning', 'on'], ['webSearch', true], ['promptProfile', 'standard'], ['rerankTopN', 8], ['keepMax', 5]] as const) {
    it(`refuses a cloud PUT that sets the Private-only ${key} with a 400, and saves nothing`, async () => {
      const before = kv.values.get(configPaths.aiModels)
      const r = await put('cloud', 'sha256:' + '0'.repeat(64), { [key]: value })
      expect(r.status, r.text).to.equal(400)
      expect(r.text).to.include(`${key} can only be set in a private mode`)
      expect(kv.values.get(configPaths.aiModels)).to.equal(before)
    })
  }

  it('sends the local model to its health check with its mark, which a Private floor needs to let it through', async () => {
    const p = await preview('cpu')
    const r = await put('cpu', p.diffHash)
    expect(r.status, r.text).to.equal(200)
    const checked = backend.calls.filter((c) => c.path === HEALTH).map((c) => c.body as Record<string, unknown>)
    expect(checked.length).to.be.greaterThan(0)
    expect(checked.map((b) => b.locality)).to.deep.equal(checked.map(() => 'local'))
  })

  it('checks the local model, saves the mode and the re-points in one write, and tells the LLM consumers', async () => {
    const p = await preview('cpu', { webSearch: true })
    const r = await put('cpu', p.diffHash, { webSearch: true })
    expect(r.status, r.text).to.equal(200)
    expect(r.type).to.match(/^text\/event-stream/)
    const events = sseEvents(r.text)
    expect(events.map((e) => [e.event, e.data.step ?? null])).to.deep.equal([
      ['progress', 'validating'],
      ['progress', 'health_check'],
      ['progress', 'saving'],
      ['progress', 'publishing'],
      ['done', null],
    ])
    const doc = storedModels(kv)
    expect(events[4]!.data).to.deep.equal({ changed: true, mode: 'cpu', docDigest: docDigest(kv.values.get(configPaths.aiModels)) })
    expect(doc.aiMode).to.deep.include({ mode: 'cpu', overrides: { webSearch: true }, contractVersion: 1 })
    expect(doc.aiMode.appliedPreset).to.include({ diffHash: p.diffHash, by: ADMIN })
    expect(new Date(doc.aiMode.appliedPreset.at).toString()).to.not.equal('Invalid Date')
    expect(doc.llm.map((m: any) => [m.modelKey, m.isDefault])).to.deep.equal([['mk-cloud', false], ['mk-local', true]])
    expect(doc.modelRoles.indexing.modelKey).to.equal('mk-local')
    // Nothing created or deleted.
    expect(doc.llm).to.have.length(2)
    const checks = backend.callsTo('POST', HEALTH)
    expect(checks).to.have.length(1)
    expect((checks[0]!.body as any).configuration.endpoint).to.equal('http://ollama.internal:11434')
    expect(published()).to.deep.equal([EventType.LLMConfiguredEvent])
    expect(r.text).to.not.contain('sk-mk-cloud-secret')
  })

  it('GET /ai-mode names the document it read with the digest a preview and the job use', async () => {
    const read = async () => {
      const r = await call(s, 'GET', '/ai-mode')
      expect(r.status, r.text).to.equal(200)
      return r.json
    }
    const before = await read()
    const p = await preview('cpu')
    expect(before.docDigest).to.equal(p.docDigest)
    expect(before.docDigest).to.equal(docDigest(kv.values.get(configPaths.aiModels)))
    const done = sseEvents((await put('cpu', p.diffHash)).text).at(-1)!
    const after = await read()
    expect(after.stored.mode).to.equal('cpu')
    expect(after.docDigest).to.equal(done.data.docDigest)
    expect(after.docDigest).to.not.equal(before.docDigest)
  })

  it('answers a repeat of the stored mode with one done{changed:false}, whatever the hash, and writes nothing', async () => {
    const p = await preview('cpu')
    await put('cpu', p.diffHash)
    const before = kv.values.get(configPaths.aiModels)
    backend.reset()
    const r = await put('cpu', 'sha256:anything')
    expect(r.status, r.text).to.equal(200)
    expect(r.type).to.match(/^text\/event-stream/)
    expect(sseEvents(r.text)).to.deep.equal([{ event: 'done', data: { changed: false, mode: 'cpu', docDigest: docDigest(before) } }])
    expect(kv.values.get(configPaths.aiModels)).to.equal(before)
    expect(backend.calls).to.have.length(0)
  })

  it('a reload event the broker refused ends the job with AI_MODE_PUBLISH_FAILED, and the same request sends it again', async () => {
    const p = await preview('cpu')
    s.aiEvents.publishEvent.rejects(new Error('broker down'))
    const r = await put('cpu', p.diffHash)
    expect(sseEvents(r.text).at(-1)).to.deep.equal({ event: 'error', data: { code: 'AI_MODE_PUBLISH_FAILED' } })
    expect(r.text).to.not.contain('broker down')
    // The mode is saved: only the services' reload is missing.
    expect(storedModels(kv).aiMode.mode).to.equal('cpu')
    const before = kv.values.get(configPaths.aiModels)
    s.aiEvents.publishEvent.resetBehavior()
    s.aiEvents.publishEvent.resolves()
    s.aiEvents.publishEvent.resetHistory()
    const again = await put('cpu', p.diffHash)
    expect(sseEvents(again.text)).to.deep.equal([{ event: 'done', data: { changed: false, mode: 'cpu', docDigest: docDigest(before) } }])
    expect(kv.values.get(configPaths.aiModels)).to.equal(before)
    expect(published()).to.deep.equal([EventType.LLMConfiguredEvent])
  })

  it('refuses a hash previewed for other overrides, even when the diff is the same, and saves nothing', async () => {
    // 24 is cpu's own rerankTopN: the diff is the same as with no override, but the stored settings would not be.
    const p = await preview('cpu')
    const before = kv.values.get(configPaths.aiModels)
    const r = await put('cpu', p.diffHash, { rerankTopN: 24 })
    expect(r.status, r.text).to.equal(409)
    expect(r.json.error.code).to.equal('AI_MODE_DIFF_CHANGED')
    expect(kv.values.get(configPaths.aiModels)).to.equal(before)
  })

  it('a replay of a confirmed preview after it was applied is refused as changed, not applied twice', async () => {
    const p = await preview('cpu')
    await put('cpu', p.diffHash)
    const r = await put('cpu', p.diffHash, { webSearch: true })
    expect(r.status, r.text).to.equal(409)
    expect(r.json.error.code).to.equal('AI_MODE_DIFF_CHANGED')
  })

  it('a model that fails its check ends the job with HEALTH_CHECK_FAILED and nothing written or published', async () => {
    backend.on('POST', HEALTH, { status: 400, body: { message: 'model not found sk-provider-echo' } })
    const before = kv.values.get(configPaths.aiModels)
    const r = await put('cpu', (await preview('cpu')).diffHash)
    const events = sseEvents(r.text)
    expect(events[events.length - 1]).to.deep.equal({ event: 'error', data: { code: 'HEALTH_CHECK_FAILED', modelKey: 'mk-local' } })
    expect(r.text).to.not.contain('sk-provider-echo')
    expect(kv.values.get(configPaths.aiModels)).to.equal(before)
    expect(published()).to.deep.equal([])
  })

  // The AI service's sign-in 503 comes before any check, as FastAPI's `{detail}`. It is relayed as the other
  // health-check routes relay it (the 503, our own sentence or the stock one, Retry-After), not as a refused model.
  for (const [detail, shown] of [
    [
      "We couldn't confirm your sign-in just now. Please try again in a few seconds.",
      "We couldn't confirm your sign-in just now. Please try again in a few seconds.",
    ],
    ['upstream pool exhausted at 10.0.0.7', 'This part of PipesHub is briefly unavailable. Please try again in 5 seconds.'],
  ] as const) {
    it(`a 503 before the check ends the job as that 503, retryable, not HEALTH_CHECK_FAILED: "${shown}"`, async () => {
      backend.on('POST', HEALTH, { status: 503, body: { detail }, headers: { 'retry-after': '5' } })
      const before = kv.values.get(configPaths.aiModels)
      const r = await put('cpu', (await preview('cpu')).diffHash)
      const events = sseEvents(r.text)
      expect(events[events.length - 1]).to.deep.equal({
        event: 'error',
        data: { code: 'HTTP_SERVICE_UNAVAILABLE', status: 503, message: shown, retryAfter: '5', modelKey: 'mk-local' },
      })
      expect(r.text).to.not.contain('10.0.0.7')
      expect(kv.values.get(configPaths.aiModels)).to.equal(before)
      expect(published()).to.deep.equal([])
    })
  }

  it("a check's own 503 answer is the model's refusal: HEALTH_CHECK_FAILED, its words not sent", async () => {
    backend.on('POST', HEALTH, { status: 503, body: { status: 'error', message: 'provider down sk-provider-echo' } })
    const r = await put('cpu', (await preview('cpu')).diffHash)
    const events = sseEvents(r.text)
    expect(events[events.length - 1]).to.deep.equal({ event: 'error', data: { code: 'HEALTH_CHECK_FAILED', modelKey: 'mk-local' } })
    expect(r.text).to.not.contain('sk-provider-echo')
  })

  it('a check that outlasts AI_MODE_HEALTH_TIMEOUT_MS fails the same way', async () => {
    process.env.AI_MODE_HEALTH_TIMEOUT_MS = '200'
    backend.on('POST', HEALTH, { status: 200, body: {}, delayMs: 3000 })
    const before = kv.values.get(configPaths.aiModels)
    const r = await put('cpu', (await preview('cpu')).diffHash)
    const events = sseEvents(r.text)
    expect(events[events.length - 1]!.data.code).to.equal('HEALTH_CHECK_FAILED')
    expect(kv.values.get(configPaths.aiModels)).to.equal(before)
  })

  describe('the local models a change keeps', () => {
    // A switch back to a Private mode re-points nothing when the local models were kept from an earlier switch, but
    // one of them may have gone away since: the change checks every LLM it keeps as a default or a role.
    const KEPT = () => ({
      llm: [localEntry('mk-local', true, 'http://ollama-a.internal:11434'), localEntry('mk-role', false, 'http://ollama-b.internal:11434')],
      embedding: [],
      modelRoles: { indexing: { modelType: 'llm', modelKey: 'mk-role' } },
      aiMode: { mode: 'cloud', overrides: {}, contractVersion: 1 },
    })
    const endpoints = () => backend.callsTo('POST', HEALTH).map((c) => (c.body as any).configuration.endpoint).sort()

    it('checks the kept default and role once each before saving', async () => {
      seedModels(kv, KEPT())
      const p = await preview('cpu')
      expect([p.diff.defaults, p.diff.roles]).to.deep.equal([[], []])
      const r = await put('cpu', p.diffHash)
      expect(sseEvents(r.text).at(-1)!.event, r.text).to.equal('done')
      expect(endpoints()).to.deep.equal(['http://ollama-a.internal:11434', 'http://ollama-b.internal:11434'])
    })

    it('a kept model that fails its check ends the job with HEALTH_CHECK_FAILED and nothing written', async () => {
      seedModels(kv, KEPT())
      backend.on('POST', HEALTH, { status: 400, body: { message: 'model not found' } })
      const before = kv.values.get(configPaths.aiModels)
      const r = await put('cpu', (await preview('cpu')).diffHash)
      expect(sseEvents(r.text).at(-1)).to.deep.equal({ event: 'error', data: { code: 'HEALTH_CHECK_FAILED', modelKey: 'mk-local' } })
      expect(kv.values.get(configPaths.aiModels)).to.equal(before)
      expect(published()).to.deep.equal([])
    })

    it('a repeat of the stored mode still checks nothing', async () => {
      seedModels(kv, { ...KEPT(), aiMode: { mode: 'cpu', overrides: {}, contractVersion: 1 } })
      const r = await put('cpu', 'sha256:anything')
      expect(sseEvents(r.text).map((e) => e.event)).to.deep.equal(['done'])
      expect(backend.callsTo('POST', HEALTH)).to.have.length(0)
    })
  })

  it('a write that lands during the checks ends the job with AI_MODE_DIFF_CHANGED and keeps that write', async () => {
    const p = await preview('cpu')
    let concurrent = ''
    backend.on('POST', HEALTH, () => {
      concurrent = encrypt({ ...SEED(), llm: [...SEED().llm, localEntry('mk-added')] })
      kv.values.set(configPaths.aiModels, concurrent)
      return { status: 200, body: {} }
    })
    const r = await put('cpu', p.diffHash)
    const events = sseEvents(r.text)
    expect(events[events.length - 1]).to.deep.equal({ event: 'error', data: { code: 'AI_MODE_DIFF_CHANGED' } })
    expect(kv.values.get(configPaths.aiModels)).to.equal(concurrent)
    expect(storedModels(kv).aiMode).to.equal(undefined)
    expect(published()).to.deep.equal([])
  })

  it('a client that leaves during the checks stops the job before anything is saved', async () => {
    const p = await preview('cpu')
    backend.on('POST', HEALTH, { status: 200, body: {}, delayMs: 600 })
    const before = kv.values.get(configPaths.aiModels)
    const controller = new AbortController()
    const res = await fetch(`${s.origin}/api/v1/configurationManager/ai-mode`, {
      method: 'PUT',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ mode: 'cpu', overrides: {}, contractVersion: 1, confirmDiffHash: p.diffHash }),
      signal: controller.signal,
    })
    expect(res.status).to.equal(200)
    controller.abort()
    await new Promise((resolve) => setTimeout(resolve, 1200))
    expect(backend.callsTo('POST', HEALTH)).to.have.length(1)
    expect(kv.values.get(configPaths.aiModels)).to.equal(before)
    expect(published()).to.deep.equal([])
  })

  it('a client that leaves while the settings are first read stops the job before anything is saved', async () => {
    // The handler is called directly, so the response's close is emitted while the first read is held, and the
    // assertions run after the handler has returned.
    const p = await preview('cpu')
    const before = kv.values.get(configPaths.aiModels)
    const realGet = kv.get.bind(kv)
    let reading!: () => void
    const started = new Promise<void>((resolve) => (reading = resolve))
    let release!: () => void
    const held = new Promise<void>((resolve) => (release = resolve))
    let first = true
    sinon.stub(kv, 'get').callsFake(async (key: string) => {
      if (first) {
        first = false
        reading()
        await held
      }
      return realGet(key)
    })
    sinon.stub(health, 'healthCheckModel').resolves({ ok: true, message: 'healthy' } as never)
    const res: any = Object.assign(new EventEmitter(), {
      writableEnded: false,
      setHeader: () => undefined,
      flushHeaders: () => undefined,
      write: () => true,
      end: () => {
        res.writableEnded = true
      },
    })
    const save = sinon.stub().resolves(true)
    const events = { start: sinon.stub().resolves(), publishEvent: sinon.stub().resolves(), stop: sinon.stub().resolves() }
    const handler = updateAiMode(kv as never, save, events as never, buildConfig('http://127.0.0.1:1') as never)
    const req: any = { user: { userId: ADMIN, orgId: 'o' }, headers: {}, body: { mode: 'cpu', overrides: {}, contractVersion: 1, confirmDiffHash: p.diffHash } }
    const next = sinon.stub()
    const done = runWithOrgContext(makeOrgContext({ orgId: 'o', userId: ADMIN, kind: 'user', source: 'jwt' }), () =>
      handler(req, res, next as never),
    )
    await started
    res.emit('close')
    release()
    await done
    expect(next.called, String(next.firstCall?.args[0])).to.equal(false)
    expect(save.called).to.equal(false)
    expect(kv.values.get(configPaths.aiModels)).to.equal(before)
    expect(events.publishEvent.called).to.equal(false)
  })

  describe('a save whose reply was lost', () => {
    // A store can apply the compare-and-set and lose its reply: it throws, or (etcd, PostgreSQL) answers false, and
    // the repository's retry then finds this job's own document. The job reads what is stored before answering.
    const putAs = async (mode: string, confirmDiffHash: string) => {
      const id = newRequestId('ai-mode')
      const res = await fetch(`${s.origin}/api/v1/configurationManager/ai-mode`, {
        method: 'PUT',
        headers: { 'content-type': 'application/json', 'x-request-id': id },
        body: JSON.stringify({ mode, overrides: {}, contractVersion: 1, confirmDiffHash }),
      })
      return { text: await res.text(), id }
    }
    const auditLines = (records: LogRecord[], id: string) =>
      recordsOf(records, id).filter((r) => r.service === 'audit').map((r) => r.message)
    /** The store's compare-and-set, with `first` in place of the first call. */
    const firstCas = (first: (key: string, next: string) => Promise<boolean>) => {
      let calls = 0
      sinon.stub(kv, 'compareAndSet').callsFake(async (key: string, expected: unknown, next: unknown) => {
        calls += 1
        if (calls === 1) return first(key, next as string)
        return MemoryKvStore.prototype.compareAndSet.call(kv, key, expected as never, next as never)
      })
    }

    for (const [how, lose] of [
      ['throws', async () => { throw new Error('connection reset after the write') }],
      ['answers false', async () => false],
    ] as const) {
      it(`one that ${how} ends done{reconciled:true, audited:true}, with its audit line, and still publishes`, async () => {
        const records = captureLogRecords()
        const p = await preview('cpu')
        let ours = ''
        firstCas(async (key, next) => {
          kv.values.set(key, next)
          ours = next
          return lose()
        })
        const r = await putAs('cpu', p.diffHash)
        const events = sseEvents(r.text)
        expect(events.at(-1), r.text).to.deep.equal({
          event: 'done',
          data: { changed: true, mode: 'cpu', docDigest: docDigest(ours), reconciled: true, audited: true },
        })
        expect(kv.values.get(configPaths.aiModels)).to.equal(ours)
        expect(storedModels(kv).aiMode.mode).to.equal('cpu')
        expect(auditLines(records, r.id)).to.deep.equal(['config.ai_models.update'])
        expect(published()).to.deep.equal([EventType.LLMConfiguredEvent])
      })
    }

    it("reports the digest of its own write, not of a later writer's document that kept its mode", async () => {
      const p = await preview('cpu')
      let ours = ''
      let later = ''
      firstCas(async (key, next) => {
        ours = next
        const doc = decrypt(next)
        later = encrypt({ ...doc, llm: [...doc.llm, localEntry('mk-added')] })
        kv.values.set(key, later)
        throw new Error('connection reset after the write')
      })
      const r = await put('cpu', p.diffHash)
      const done = sseEvents(r.text).at(-1)!
      expect(done.event, r.text).to.equal('done')
      expect(done.data).to.include({ reconciled: true, docDigest: docDigest(ours) })
      expect(done.data.docDigest).to.not.equal(docDigest(later))
    })

    it('one that answers false and cannot be read back ends AI_MODE_SAVE_FAILED, never AI_MODE_DIFF_CHANGED', async () => {
      const p = await preview('cpu')
      const realGet = kv.get.bind(kv)
      let readsAfter = -1
      firstCas(async (key, next) => {
        kv.values.set(key, next)
        readsAfter = 0
        return false
      })
      // The repository's retry reads this job's own document (and stops); the reread after it fails.
      sinon.stub(kv, 'get').callsFake(async (key: string) => {
        if (readsAfter >= 0 && ++readsAfter > 1) throw new Error('store unreachable')
        return realGet(key)
      })
      const r = await put('cpu', p.diffHash)
      expect(sseEvents(r.text).at(-1)).to.deep.equal({ event: 'error', data: { code: 'AI_MODE_SAVE_FAILED' } })
      expect(storedModels(kv).aiMode.mode).to.equal('cpu')
    })

    it("one that lost to another writer's document still ends AI_MODE_DIFF_CHANGED and keeps that document", async () => {
      const p = await preview('cpu')
      const concurrent = encrypt({ ...SEED(), llm: [...SEED().llm, localEntry('mk-added')] })
      firstCas(async (key) => {
        kv.values.set(key, concurrent)
        return false
      })
      const r = await put('cpu', p.diffHash)
      expect(sseEvents(r.text).at(-1)).to.deep.equal({ event: 'error', data: { code: 'AI_MODE_DIFF_CHANGED' } })
      expect(kv.values.get(configPaths.aiModels)).to.equal(concurrent)
      expect(published()).to.deep.equal([])
    })

    it('whose audit entry cannot then be recorded ends done{audited:false} with one ERROR line', async () => {
      const records = captureLogRecords()
      const p = await preview('cpu')
      sinon.stub(kv, 'compareAndSet').callsFake(async (key: string, _expected: unknown, next: unknown) => {
        kv.values.set(key, next as string)
        throw new Error('connection reset after the write')
      })
      const r = await putAs('cpu', p.diffHash)
      expect(sseEvents(r.text).at(-1)).to.deep.equal({
        event: 'done',
        data: { changed: true, mode: 'cpu', docDigest: docDigest(kv.values.get(configPaths.aiModels)), reconciled: true, audited: false },
      })
      expect(recordsOf(records, r.id).filter((x) => x.message === 'ai_mode.save.unaudited').map((x) => x.level)).to.deep.equal(['error'])
      expect(storedModels(kv).aiMode.mode).to.equal('cpu')
      expect(published()).to.deep.equal([EventType.LLMConfiguredEvent])
    })
  })

  it('a store that fails to answer after the save landed still ends done, never AI_MODE_SAVE_FAILED', async () => {
    const p = await preview('cpu')
    const realGet = kv.get.bind(kv)
    let saved = false
    sinon.stub(kv, 'compareAndSet').callsFake(async (key: string, expected: unknown, next: unknown) => {
      const wrote = await MemoryKvStore.prototype.compareAndSet.call(kv, key, expected as never, next as never)
      saved = wrote
      return wrote
    })
    // Every read after the save fails: the job must not mistake that for a failed save.
    sinon.stub(kv, 'get').callsFake(async (key: string) => {
      if (saved) throw new Error('store unreachable after the save')
      return realGet(key)
    })
    const r = await put('cpu', p.diffHash)
    const events = sseEvents(r.text)
    expect(events[events.length - 1]).to.deep.equal({
      event: 'done',
      // The digest of the document this job wrote, taken from its own write.
      data: { changed: true, mode: 'cpu', docDigest: docDigest(kv.values.get(configPaths.aiModels)) },
    })
    expect(r.text).to.not.contain('AI_MODE_SAVE_FAILED')
    expect(r.text).to.not.contain('store unreachable')
    expect(published()).to.deep.equal([EventType.LLMConfiguredEvent])
  })

  it('a save that failed and did not land ends with an error code and publishes nothing', async () => {
    const p = await preview('cpu')
    const before = kv.values.get(configPaths.aiModels)
    sinon.stub(kv, 'compareAndSet').rejects(new Error('store down'))
    const r = await put('cpu', p.diffHash)
    const events = sseEvents(r.text)
    expect(events[events.length - 1]).to.deep.equal({ event: 'error', data: { code: 'AI_MODE_SAVE_FAILED' } })
    expect(r.text).to.not.contain('store down')
    expect(kv.values.get(configPaths.aiModels)).to.equal(before)
    expect(published()).to.deep.equal([])
  })

  it('switching back to cloud checks nothing and re-points nothing', async () => {
    await put('cpu', (await preview('cpu')).diffHash)
    const roles = storedModels(kv).modelRoles
    backend.reset()
    const p = await preview('cloud')
    expect([p.diff.roles, p.diff.defaults]).to.deep.equal([[], []])
    const r = await put('cloud', p.diffHash)
    expect(sseEvents(r.text).map((e) => e.event)).to.deep.equal(['progress', 'progress', 'progress', 'done'])
    expect(backend.calls).to.have.length(0)
    expect(storedModels(kv).aiMode.mode).to.equal('cloud')
    expect(storedModels(kv).modelRoles).to.deep.equal(roles)
  })
})

describe('PUT /ai-mode: keep-alive while the job runs', () => {
  withSecretKey()
  const env = envGuard()
  beforeEach(() => {
    env.snapshot()
    process.env.PIPESHUB_PRIVATE_AI_MODES = 'true'
    delete process.env.PIPESHUB_AI_MODE
  })
  afterEach(() => {
    sinon.restore()
    env.restore()
  })

  it(`writes a keep-alive comment every ${KEEP_ALIVE_MS / 1000} s, and stops once the job ends`, async () => {
    const kv = new MemoryKvStore()
    seedModels(kv, SEED())
    const doc = storedModels(kv)
    const digest = docDigest(kv.values.get(configPaths.aiModels))
    const diff = computeDiff(doc, { mode: 'cloud', overrides: {} }, { mode: 'cpu', overrides: {} })
    let finishCheck!: (value: { ok: boolean; message: string }) => void
    sinon.stub(health, 'healthCheckModel').returns(new Promise((resolve) => (finishCheck = resolve)))
    const clock = sinon.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    const writes: string[] = []
    const res: any = {
      writableEnded: false,
      setHeader: () => undefined,
      flushHeaders: () => undefined,
      on: () => res,
      write: (chunk: string) => writes.push(chunk),
      end: () => {
        res.writableEnded = true
      },
    }
    const save = sinon.stub().callsFake(async (_by, expected, encrypted) => kv.compareAndSet(configPaths.aiModels, expected, encrypted))
    const events = { start: sinon.stub().resolves(), publishEvent: sinon.stub().resolves(), stop: sinon.stub().resolves() }
    const handler = updateAiMode(kv as never, save, events as never, buildConfig('http://127.0.0.1:1') as never)
    const req: any = { user: { userId: ADMIN, orgId: 'o' }, headers: {}, body: { mode: 'cpu', overrides: {}, contractVersion: 1, confirmDiffHash: diffHash(diff, digest, { mode: 'cpu', overrides: {} }) } }
    // The org comes from the context the auth middleware binds, never from the request user.
    const done = runWithOrgContext(makeOrgContext({ orgId: 'o', userId: ADMIN, kind: 'user', source: 'jwt' }), () =>
      handler(req, res, sinon.stub() as never),
    )
    for (let i = 0; i < 50 && !writes.some((w) => w.includes('health_check')); i++) await Promise.resolve()
    const keepAlives = () => writes.filter((w) => w === ': keep-alive\n\n').length
    clock.tick(KEEP_ALIVE_MS - 1)
    expect(keepAlives()).to.equal(0)
    clock.tick(1)
    expect(keepAlives()).to.equal(1)
    clock.tick(KEEP_ALIVE_MS)
    expect(keepAlives()).to.equal(2)
    finishCheck({ ok: true, message: 'healthy' })
    await done
    clock.tick(KEEP_ALIVE_MS * 3)
    expect(keepAlives()).to.equal(2)
    expect(writes[writes.length - 1]).to.match(/^event: done\n/)
    clock.restore()
  })
})

describe('AI mode routes read the org from the bound context', () => {
  withSecretKey()
  afterEach(() => sinon.restore())

  it('asks the edition about the org the context names, not the one on the request user', async () => {
    const kv = new MemoryKvStore()
    seedModels(kv, SEED())
    const blockers = sinon.stub(edition, 'aiModeCardBlockers').resolves([])
    const res: any = { status: () => res, json: sinon.stub() }
    const next = sinon.stub()
    const req: any = { user: { userId: ADMIN, orgId: 'org-from-the-request-user' }, headers: {} }
    await runWithOrgContext(makeOrgContext({ orgId: 'org-from-the-token', userId: ADMIN, kind: 'user', source: 'jwt' }), () =>
      getAiMode(kv as never, {})(req, res, next),
    )
    expect(next.called, String(next.firstCall?.args[0])).to.equal(false)
    expect(blockers.calledOnceWithExactly('org-from-the-token')).to.equal(true)
  })

  it('fails closed with no bound org', async () => {
    const kv = new MemoryKvStore()
    seedModels(kv, SEED())
    const res: any = { status: () => res, json: sinon.stub() }
    const next = sinon.stub()
    await getAiMode(kv as never, {})({ user: { userId: ADMIN, orgId: 'o' }, headers: {} } as never, res, next)
    expect(next.calledOnce).to.equal(true)
    expect(res.json.called).to.equal(false)
  })
})
