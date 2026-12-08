import { expect } from 'chai'
import sinon from 'sinon'
import * as userAdminService from '../../../src/modules/user_management/services/user-admin.service'
import * as orgUtils from '../../../src/modules/user_management/utils/org.utils'
import { registerAppUpstreams } from '../../../src/modules/tokens_manager/config/config'
import { registerUpstreams } from '../../../src/libs/http/upstream-call'
import { configPaths } from '../../../src/modules/configuration_manager/paths/paths'
import { FakeBackend, buildConfig } from '../tokens_manager/routes/connectors-http-harness'
import { MemoryKvStore, call, cloudLlm, localEntry, seedModels, serve, storedModels, withSecretKey, type Served } from './support/ai-mode-http'

// An admin marks a model local (`locality: "local"`) on the routes that write model entries. Each route keeps the
// mark, refuses it on an endpoint that is not local, and drops it (with a warning) when an update moves the model
// to an endpoint that is not local. A schema that stripped the key would lose the mark without a word.

const LOCAL = 'http://ollama.internal:11434'
const PUBLIC = 'https://api.example.com/v1'

describe('AI model locality on every route that writes a model', function () {
  this.timeout(30000)
  withSecretKey()
  const backend = new FakeBackend()
  let kv: MemoryKvStore
  let s: Served

  before(() => backend.start())
  after(() => backend.stop())
  beforeEach(async () => {
    backend.reset()
    registerAppUpstreams(buildConfig(backend.url))
    for (const path of ['/api/v1/health-check/llm', '/api/v1/health-check/embedding', '/api/v1/llm-health-check', '/api/v1/embedding-health-check', '/api/v1/model-endpoint-check']) {
      backend.on('POST', path, { status: 200, body: { status: 'healthy' } })
    }
    sinon.stub(userAdminService, 'isUserOrgAdmin').resolves(true)
    sinon.stub(orgUtils, 'findActiveOrgById').resolves({ accountType: 'business' } as never)
    kv = new MemoryKvStore()
    seedModels(kv, { llm: [cloudLlm('mk-cloud', true), localEntry('mk-local', false, LOCAL)], embedding: [] })
    s = await serve(kv, backend.url)
  })
  afterEach(async () => {
    await s.close()
    registerUpstreams({})
    sinon.restore()
  })

  const llm = () => storedModels(kv).llm as Array<Record<string, any>>
  const byModel = (model: string) => llm().find((m) => m.configuration.model === model)
  const refused = async (method: string, path: string, body: unknown) => {
    const before = kv.values.get(configPaths.aiModels)
    const r = await call(s, method, path, body)
    expect(r.status, r.text).to.equal(400)
    expect(r.json.error.code).to.equal('LOCALITY_NOT_PRIVATE')
    expect(kv.values.get(configPaths.aiModels)).to.equal(before)
  }

  it('reads the mark back from GET /aiModelsConfig and GET /ai-models', async () => {
    const config = await call(s, 'GET', '/aiModelsConfig')
    expect(config.status, config.text).to.equal(200)
    expect(JSON.stringify(config.json)).to.contain('"locality":"local"')
    const list = await call(s, 'GET', '/ai-models')
    expect(list.status, list.text).to.equal(200)
    expect(JSON.stringify(list.json)).to.contain('"locality":"local"')
  })

  describe('the provider decides first, the address second', () => {
    // These providers' clients call their vendor's own address and never read `endpoint`, so a local endpoint typed
    // into one is not where its requests go.
    for (const provider of ['anthropic', 'gemini', 'groq', 'mistral', 'bedrock', 'cohere', 'xai', 'openRouter', 'vertexAI', 'minimax', 'fireworks']) {
      it(`refuses the mark on ${provider} even with a local endpoint`, () =>
        refused('POST', '/ai-models/providers', { modelType: 'llm', provider, configuration: { model: 'm', apiKey: 'k', endpoint: 'http://127.0.0.1:9' }, locality: 'local' }))
    }
    it('refuses the mark on a provider it does not know', () =>
      refused('POST', '/ai-models/providers', { modelType: 'llm', provider: 'brandNewProvider', configuration: { model: 'm', endpoint: LOCAL }, locality: 'local' }))
    it('refuses the mark on a known provider for a model type its address does not serve', () =>
      refused('POST', '/ai-models/providers', { modelType: 'ocr', provider: 'openAICompatible', configuration: { model: 'm', endpoint: LOCAL }, locality: 'local' }))
    for (const [provider, modelType] of [['ollama', 'llm'], ['openAICompatible', 'llm'], ['lmStudio', 'llm'], ['litellmProxy', 'llm'], ['openAICompatible', 'embedding'], ['fireworks', 'embedding']]) {
      it(`keeps the mark on ${provider} ${modelType} at a private address`, async () => {
        const r = await call(s, 'POST', '/ai-models/providers', { modelType, provider, configuration: { model: `m-${provider}-${modelType}`, apiKey: 'k', endpoint: 'http://10.0.0.5:8000/v1' }, locality: 'local' })
        expect(r.status, r.text).to.equal(200)
        const saved = (storedModels(kv)[modelType] as Array<Record<string, any>>).find((m) => m.configuration.model === `m-${provider}-${modelType}`)
        expect(saved!.locality).to.equal('local')
      })
    }
    it('keeps the mark on the official OpenAI provider only when its base URL, which its client uses, is private', async () => {
      const r = await call(s, 'POST', '/ai-models/providers', { modelType: 'llm', provider: 'openAI', configuration: { model: 'gpt-local', apiKey: 'k', endpoint: 'http://192.168.1.20:8000/v1' }, locality: 'local' })
      expect(r.status, r.text).to.equal(200)
      expect(byModel('gpt-local')!.locality).to.equal('local')
      await refused('POST', '/ai-models/providers', { modelType: 'llm', provider: 'openAI', configuration: { model: 'gpt-4o', apiKey: 'k', endpoint: 'https://api.openai.com/v1' }, locality: 'local' })
    })
    it('refuses the mark on the batch route for a provider with a fixed address', () =>
      refused('POST', '/ai-models/providers/batch', { modelType: 'llm', provider: 'anthropic', configuration: { apiKey: 'k', endpoint: 'http://127.0.0.1:9' }, models: [{ model: 'claude' }], locality: 'local' }))
    it('refuses the mark in a bulk save for a provider with a fixed address', () =>
      refused('POST', '/aiModelsConfig', { llm: [{ provider: 'gemini', modelKey: 'g', isDefault: true, locality: 'local', configuration: { model: 'g', apiKey: 'k', endpoint: 'http://127.0.0.1:9' } }], embedding: [] }))
    it('a mark stored before this rule on a fixed-address provider does not make a Private mode available', async () => {
      process.env.PIPESHUB_PRIVATE_AI_MODES = 'true'
      try {
        seedModels(kv, { llm: [{ ...cloudLlm('mk-claude', true), provider: 'anthropic', locality: 'local', configuration: { model: 'c', apiKey: 'k', endpoint: 'http://127.0.0.1:9' } }], embedding: [] })
        const r = await call(s, 'GET', '/ai-mode')
        expect(r.status, r.text).to.equal(200)
        expect(r.json.cards.cpu).to.deep.equal({ state: 'blocked', reasons: ['NO_LOCAL_LLM'] })
      } finally {
        delete process.env.PIPESHUB_PRIVATE_AI_MODES
      }
    })
  })

  describe('POST /ai-models/providers', () => {
    it('keeps the mark on a local endpoint', async () => {
      const r = await call(s, 'POST', '/ai-models/providers', { modelType: 'llm', provider: 'ollama', configuration: { model: 'llama3', endpoint: LOCAL }, locality: 'local' })
      expect(r.status, r.text).to.equal(200)
      expect(byModel('llama3')!.locality).to.equal('local')
    })
    it('refuses the mark on a public endpoint', () =>
      refused('POST', '/ai-models/providers', { modelType: 'llm', provider: 'ollama', configuration: { model: 'llama3', endpoint: PUBLIC }, locality: 'local' }))
    it('refuses the mark without an endpoint', () =>
      refused('POST', '/ai-models/providers', { modelType: 'llm', provider: 'openAI', configuration: { model: 'gpt-4o', apiKey: 'sk-x' }, locality: 'local' }))
    it('refuses a value other than "local"', async () => {
      const r = await call(s, 'POST', '/ai-models/providers', { modelType: 'llm', provider: 'ollama', configuration: { model: 'llama3', endpoint: LOCAL }, locality: 'remote' })
      expect(r.status, r.text).to.equal(400)
    })
  })

  describe('PUT /ai-models/providers/:modelType/:modelKey', () => {
    const update = (configuration: Record<string, unknown>, extra: Record<string, unknown> = {}) =>
      call(s, 'PUT', '/ai-models/providers/llm/mk-local', { provider: 'ollama', configuration: { model: 'qwen3:8b', ...configuration }, ...extra })

    it('keeps a mark the request leaves out while the endpoint stays local', async () => {
      const r = await update({ endpoint: LOCAL })
      expect(r.status, r.text).to.equal(200)
      expect(r.json.warnings).to.equal(undefined)
      expect(byModel('qwen3:8b')!.locality).to.equal('local')
    })
    it('drops the mark, with a warning, when the endpoint moves somewhere not local', async () => {
      const r = await update({ endpoint: PUBLIC, apiKey: 'sk-retyped' })
      expect(r.status, r.text).to.equal(200)
      expect(r.json.warnings.map((w: { code: string }) => w.code)).to.deep.equal(['LOCALITY_REMOVED'])
      expect(byModel('qwen3:8b')).to.not.have.property('locality')
    })
    it('removes the mark on null', async () => {
      const r = await update({ endpoint: LOCAL }, { locality: null })
      expect(r.status, r.text).to.equal(200)
      expect(byModel('qwen3:8b')).to.not.have.property('locality')
    })
    it('sets the mark on a model already on a local endpoint', async () => {
      seedModels(kv, { llm: [{ ...localEntry('mk-local', false, LOCAL), locality: undefined }] })
      const r = await update({ endpoint: LOCAL }, { locality: 'local' })
      expect(r.status, r.text).to.equal(200)
      expect(byModel('qwen3:8b')!.locality).to.equal('local')
    })
    it('refuses the mark on a model whose endpoint is public', () =>
      refused('PUT', '/ai-models/providers/llm/mk-cloud', { provider: 'openAI', configuration: { model: 'gpt-4o' }, locality: 'local' }))
  })

  describe('POST /ai-models/providers/batch', () => {
    it('marks every model it adds on a local endpoint', async () => {
      const r = await call(s, 'POST', '/ai-models/providers/batch', { modelType: 'llm', provider: 'ollama', configuration: { endpoint: LOCAL }, models: [{ model: 'phi4' }, { model: 'gemma3' }], locality: 'local' })
      expect(r.status, r.text).to.equal(200)
      expect([byModel('phi4')!.locality, byModel('gemma3')!.locality]).to.deep.equal(['local', 'local'])
    })
    it('refuses the mark on a public endpoint before it streams', () =>
      refused('POST', '/ai-models/providers/batch', { modelType: 'llm', provider: 'ollama', configuration: { endpoint: PUBLIC }, models: [{ model: 'phi4' }], locality: 'local' }))
  })

  // The AI service's health check decides locality from the entry it is sent: in a Private mode a model sent without
  // its mark is refused as not local, so every route that checks a model it is saving sends the mark.
  describe('the health check is sent the mark', () => {
    const checked = (path: string) =>
      backend.calls.filter((c) => c.path === path).map((c) => c.body as Record<string, unknown>)

    it('when a model is added', async () => {
      const r = await call(s, 'POST', '/ai-models/providers', { modelType: 'llm', provider: 'ollama', configuration: { model: 'llama3', endpoint: LOCAL }, locality: 'local' })
      expect(r.status, r.text).to.equal(200)
      expect(checked('/api/v1/health-check/llm').map((b) => b.locality)).to.deep.equal(['local'])
    })
    it('when a model is updated and keeps its mark', async () => {
      const r = await call(s, 'PUT', '/ai-models/providers/llm/mk-local', { provider: 'ollama', configuration: { model: 'qwen3:8b', endpoint: LOCAL } })
      expect(r.status, r.text).to.equal(200)
      expect(checked('/api/v1/health-check/llm').map((b) => b.locality)).to.deep.equal(['local'])
    })
    it('when a model is updated and the mark is removed', async () => {
      const r = await call(s, 'PUT', '/ai-models/providers/llm/mk-local', { provider: 'ollama', configuration: { model: 'qwen3:8b', endpoint: LOCAL }, locality: null })
      expect(r.status, r.text).to.equal(200)
      expect(checked('/api/v1/health-check/llm').map((b) => b.locality)).to.deep.equal([undefined])
    })
    it('when a model becomes the default', async () => {
      const r = await call(s, 'PUT', '/ai-models/default/llm/mk-local', {})
      expect(r.status, r.text).to.equal(200)
      expect(checked('/api/v1/health-check/llm').map((b) => b.locality)).to.deep.equal(['local'])
    })
    it('when models are added in a batch', async () => {
      const r = await call(s, 'POST', '/ai-models/providers/batch', { modelType: 'llm', provider: 'ollama', configuration: { endpoint: LOCAL }, models: [{ model: 'phi4' }], locality: 'local' })
      expect(r.status, r.text).to.equal(200)
      expect(checked('/api/v1/health-check/llm').map((b) => b.locality)).to.deep.equal(['local'])
    })
    it('but never for a model without the mark', async () => {
      const r = await call(s, 'POST', '/ai-models/providers', { modelType: 'llm', provider: 'openAI', configuration: { model: 'gpt-4o', apiKey: 'sk-x' } })
      expect(r.status, r.text).to.equal(200)
      expect(checked('/api/v1/health-check/llm').map((b) => 'locality' in b)).to.deep.equal([false])
    })
  })

  describe('POST /aiModelsConfig', () => {
    it('keeps the mark on each entry', async () => {
      const r = await call(s, 'POST', '/aiModelsConfig', { llm: [{ provider: 'ollama', configuration: { model: 'phi4', endpoint: LOCAL }, locality: 'local' }] })
      expect(r.status, r.text).to.equal(200)
      expect(byModel('phi4')!.locality).to.equal('local')
    })
    it('refuses the mark on a public endpoint', () =>
      refused('POST', '/aiModelsConfig', { llm: [{ provider: 'ollama', configuration: { model: 'phi4', endpoint: PUBLIC }, locality: 'local' }] }))
  })
})
