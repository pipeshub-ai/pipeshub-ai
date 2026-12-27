/// <reference types="mocha" />
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'

import * as cmConfig from '../../../../src/modules/configuration_manager/config/config'
import * as encryptorModule from '../../../../src/libs/encryptor/encryptor'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'
import {
  addAIModelProvider,
  updateAIModelProvider,
} from '../../../../src/modules/configuration_manager/controller/cm_controller'
import { batchAddAIModels } from '../../../../src/modules/configuration_manager/controller/ai_models_batch.controller'
import { correctedEndpoint } from '../../../../src/modules/configuration_manager/utils/ai-model-health'
import { AIModelsConfig } from '../../../../src/modules/configuration_manager/types/ai-models.types'

// An OpenAI-compatible endpoint without /v1 fails its health check with a bare 404. Asked to
// (`correctEndpoint`), the AI service checks it again with /v1 added and answers with the
// endpoint that worked; the model is saved with that endpoint, not the one typed.

const BASE = 'https://llm.example.com'
const appConfig = { aiBackend: 'http://ai.internal', cmBackend: 'http://cm.internal' } as any
const events = { start: async () => undefined, stop: async () => undefined, publishEvent: async () => undefined } as any

const memoryStore = (initial: AIModelsConfig = { llm: [], modelRoles: {} }) => {
  let stored = `encrypted:${JSON.stringify(initial)}`
  return {
    snapshot: (): AIModelsConfig => JSON.parse(stored.replace(/^encrypted:/, '')) as AIModelsConfig,
    async get<T>(): Promise<T | null> {
      return stored as T | null
    },
    async compareAndSet<T>(_key: string, expected: T | null, next: T): Promise<boolean> {
      if ((stored as T | null) !== expected) return false
      stored = next as string
      return true
    },
  }
}

const jsonResponse = () => {
  const res: any = { statusCode: 200, body: undefined as unknown }
  res.status = (code: number) => ((res.statusCode = code), res)
  res.json = (body: unknown) => ((res.body = body), res)
  res.setHeader = () => res
  return res
}

const stored = (endpoint: string): AIModelsConfig => ({
  llm: [{
    provider: 'openAICompatible',
    modelKey: 'llm-1',
    isDefault: true,
    isMultimodal: false,
    isReasoning: false,
    configuration: { model: 'gemma4', endpoint, apiKey: 'k-stored' },
  }],
  modelRoles: {},
})

describe('AI models: an OpenAI-compatible endpoint missing /v1', () => {
  let execute: sinon.SinonStub
  let answer: { statusCode: number; data: unknown }

  const sentBodies = () =>
    execute.getCalls().map((call) => {
      const body = (call.thisValue as { body: unknown }).body
      return (typeof body === 'string' ? JSON.parse(body) : body) as Record<string, any>
    })

  beforeEach(() => {
    answer = { statusCode: 200, data: { status: 'healthy', endpoint: `${BASE}/v1` } }
    sinon.stub(cmConfig, 'loadConfigurationManagerConfig').returns({ algorithm: 'aes-256-gcm', secretKey: 'a'.repeat(64) } as any)
    sinon.stub(encryptorModule.EncryptionService, 'getInstance').returns({
      encrypt: (value: string) => `encrypted:${value}`,
      decrypt: (value: string) => value.replace(/^encrypted:/, ''),
    } as any)
    execute = sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async () => answer as any)
  })
  afterEach(() => sinon.restore())

  describe('correctedEndpoint', () => {
    it('takes only the sent endpoint with /v1 added', () => {
      expect(correctedEndpoint({ endpoint: `${BASE}/v1` }, { endpoint: BASE })).to.equal(`${BASE}/v1`)
      expect(correctedEndpoint({ endpoint: `${BASE}/v1` }, { endpoint: ` ${BASE}/ ` })).to.equal(`${BASE}/v1`)
      expect(correctedEndpoint({ endpoint: 'https://elsewhere.example/v1' }, { endpoint: BASE })).to.equal(undefined)
      expect(correctedEndpoint({ endpoint: `${BASE}/v2` }, { endpoint: BASE })).to.equal(undefined)
      expect(correctedEndpoint({ status: 'healthy' }, { endpoint: BASE })).to.equal(undefined)
      expect(correctedEndpoint(undefined, { endpoint: BASE })).to.equal(undefined)
      expect(correctedEndpoint({ endpoint: `${BASE}/v1` }, { endpoint: undefined })).to.equal(undefined)
    })

    it('answers at once for a long run of slashes', () => {
      const started = Date.now()
      const endpoint = `${BASE}/${'/'.repeat(300_000)}x`
      expect(correctedEndpoint({ endpoint: `${endpoint}/v1` }, { endpoint })).to.equal(`${endpoint}/v1`)
      // wall-clock-ok: a linear pattern takes about 2 ms here; one that tries every slash as a start takes 50 s
      expect(Date.now() - started).to.be.lessThan(5_000)
    })
  })

  const add = async (store: ReturnType<typeof memoryStore>) => {
    const res = jsonResponse()
    await addAIModelProvider(store as any, events, appConfig)(
      {
        headers: {},
        body: { modelType: 'llm', provider: 'openAICompatible', configuration: { model: 'gemma4', endpoint: BASE, apiKey: 'k' } },
        user: { userId: 'u1', orgId: 'o1' },
      } as any,
      res,
      sinon.stub(),
    )
    return res
  }

  it('add: asks for the correction and saves the endpoint that worked', async () => {
    const store = memoryStore()

    const res = await add(store)

    expect(res.statusCode).to.equal(200)
    expect(sentBodies()[0]?.correctEndpoint).to.equal(true)
    expect(store.snapshot().llm?.[0]?.configuration.endpoint).to.equal(`${BASE}/v1`)
  })

  it('add: an answer naming another host does not move the model', async () => {
    answer = { statusCode: 200, data: { status: 'healthy', endpoint: 'https://elsewhere.example/v1' } }
    const store = memoryStore()

    await add(store)

    expect(store.snapshot().llm?.[0]?.configuration.endpoint).to.equal(BASE)
  })

  const update = async (store: ReturnType<typeof memoryStore>, configuration: Record<string, unknown>) => {
    const res = jsonResponse()
    const next = sinon.stub()
    await updateAIModelProvider(store as any, events, appConfig)(
      {
        headers: {},
        params: { modelType: 'llm', modelKey: 'llm-1' },
        body: { provider: 'openAICompatible', configuration, isDefault: true },
        user: { userId: 'u1', orgId: 'o1' },
      } as any,
      res,
      next,
    )
    return { res, next }
  }

  it('update: a new endpoint typed with its key is saved with /v1 added', async () => {
    const store = memoryStore(stored('https://old.example.com/v1'))

    const { res, next } = await update(store, { model: 'gemma4', endpoint: BASE, apiKey: 'k-new' })

    expect(next.called, String(next.firstCall?.args[0])).to.equal(false)
    expect(res.statusCode).to.equal(200)
    expect(sentBodies()[0]?.correctEndpoint).to.equal(true)
    expect(store.snapshot().llm?.[0]?.configuration.endpoint).to.equal(`${BASE}/v1`)
  })

  it('update: the stored endpoint sent again without its key is saved with /v1, not refused as a move', async () => {
    const store = memoryStore(stored(BASE))

    const { res, next } = await update(store, { model: 'gemma4', endpoint: BASE })

    expect(next.called, String(next.firstCall?.args[0])).to.equal(false)
    expect(res.statusCode).to.equal(200)
    expect(store.snapshot().llm?.[0]?.configuration.endpoint).to.equal(`${BASE}/v1`)
    expect(store.snapshot().llm?.[0]?.configuration.apiKey).to.equal('k-stored')
  })

  // Two members of one connection; the second is on `siblingEndpoint`.
  const sharedConnection = (siblingEndpoint: string): AIModelsConfig => {
    const config = stored(BASE)
    config.llm = [
      { ...config.llm![0]!, connectionId: 'conn-1' },
      {
        provider: 'openAICompatible',
        modelKey: 'llm-2',
        isDefault: false,
        isMultimodal: false,
        isReasoning: false,
        connectionId: 'conn-1',
        configuration: { model: 'gemma4-mini', endpoint: siblingEndpoint, apiKey: 'k-stored' },
      },
    ]
    return config
  }

  it('update: a corrected member leaves a connection whose other members stay at the bare endpoint', async () => {
    const store = memoryStore(sharedConnection(BASE))

    const { res } = await update(store, { model: 'gemma4', endpoint: BASE })

    expect(res.statusCode).to.equal(200)
    const [edited, sibling] = store.snapshot().llm ?? []
    expect(edited?.configuration.endpoint).to.equal(`${BASE}/v1`)
    expect(edited?.connectionId).to.be.a('string').and.not.equal('conn-1')
    // The sibling was never checked against /v1, so it is left exactly as it was.
    expect(sibling?.connectionId).to.equal('conn-1')
    expect(sibling?.configuration.endpoint).to.equal(BASE)
  })

  it('update: a corrected member stays in its connection when the other members are already at /v1', async () => {
    const store = memoryStore(sharedConnection(`${BASE}/v1`))

    await update(store, { model: 'gemma4', endpoint: BASE })

    const [edited] = store.snapshot().llm ?? []
    expect(edited?.configuration.endpoint).to.equal(`${BASE}/v1`)
    expect(edited?.connectionId).to.equal('conn-1')
  })

  it('update: a corrected model alone in its connection keeps it', async () => {
    const config = stored(BASE)
    config.llm = [{ ...config.llm![0]!, connectionId: 'conn-1' }]
    const store = memoryStore(config)

    await update(store, { model: 'gemma4', endpoint: BASE })

    expect(store.snapshot().llm?.[0]?.connectionId).to.equal('conn-1')
  })

  it('update: a model moved by another save during the check is still refused', async () => {
    const store = memoryStore(stored(BASE))
    execute.callsFake(async () => {
      const moved = stored('https://other.example.com/v1')
      await store.compareAndSet('', await store.get(), `encrypted:${JSON.stringify(moved)}`)
      return answer as any
    })

    const { res } = await update(store, { model: 'gemma4', endpoint: BASE })

    expect(res.statusCode).to.equal(409)
    expect(store.snapshot().llm?.[0]?.configuration.endpoint).to.equal('https://other.example.com/v1')
  })

  it('update: an edit that leaves the endpoint out keeps the stored one and asks for no correction', async () => {
    const store = memoryStore(stored(BASE))

    await update(store, { model: 'gemma4' })

    expect(sentBodies()[0]?.correctEndpoint).to.equal(false)
    expect(store.snapshot().llm?.[0]?.configuration.endpoint).to.equal(BASE)
  })

  const batch = async (store: ReturnType<typeof memoryStore>, connectionId?: string) => {
    const sseChunks: string[] = []
    const res: any = {
      headersSent: false, writableEnded: false, writableFinished: false,
      setHeader: () => res, flushHeaders: () => undefined, on: () => res,
      write: (chunk: string) => (sseChunks.push(chunk), true),
      end: () => ((res.writableEnded = true), (res.writableFinished = true), res),
      status: () => res, json: () => res,
    }
    await batchAddAIModels(store as any, events, appConfig)(
      {
        headers: {},
        body: {
          modelType: 'llm',
          provider: 'openAICompatible',
          configuration: { endpoint: BASE, apiKey: 'k' },
          ...(connectionId ? { connectionId } : {}),
          models: [
            { model: 'gemma4', isMultimodal: false, isReasoning: false },
            { model: 'gemma4-mini', isMultimodal: false, isReasoning: false },
          ],
        },
        on: () => undefined,
      } as any,
      res,
      () => undefined,
    )
    return sseChunks.join('')
  }

  it('batch: a new connection saves every model with the endpoint that worked', async () => {
    const store = memoryStore()

    await batch(store)

    expect(sentBodies().every((body) => body.correctEndpoint === true)).to.equal(true)
    const endpoints = (store.snapshot().llm ?? []).map((entry) => entry.configuration.endpoint)
    expect(endpoints).to.deep.equal([`${BASE}/v1`, `${BASE}/v1`])
  })

  it('batch: a model that works only at another endpoint is not saved into the same connection', async () => {
    // One model answers at the typed endpoint, the other only with /v1 added.
    execute.callsFake(async function (this: { body: unknown }) {
      const body = (typeof this.body === 'string' ? JSON.parse(this.body) : this.body) as Record<string, any>
      return {
        statusCode: 200,
        data: body.configuration.model === 'gemma4-mini'
          ? { status: 'healthy', endpoint: `${BASE}/v1` }
          : { status: 'healthy' },
      } as any
    })
    const store = memoryStore()

    const sse = await batch(store)

    const saved = store.snapshot().llm ?? []
    expect(saved).to.have.length(1)
    expect(sse).to.include('a connection has one endpoint')
    expect(sse).to.include('Add this model on its own')
  })
  it('batch: a retry that resends the typed URL joins its connection saved with /v1 added', async () => {
    // The first batch saved its models at /v1; the client retries a failed one with the URL it was given.
    const atV1 = stored(`${BASE}/v1`)
    atV1.llm![0]!.connectionId = 'conn-v1'
    answer = { statusCode: 200, data: { status: 'healthy' } }
    const store = memoryStore(atV1)

    await batch(store, 'conn-v1')

    expect(sentBodies().map((body) => body.configuration.endpoint)).to.deep.equal([`${BASE}/v1`, `${BASE}/v1`])
    const joined = (store.snapshot().llm ?? []).filter((entry) => entry.connectionId === 'conn-v1')
    expect(joined).to.have.length(3)
    expect(joined.every((entry) => entry.configuration.endpoint === `${BASE}/v1`)).to.equal(true)
  })

  it('batch: the embedding that becomes active is checked and saved before the others, which then use its endpoint', async () => {
    // Its check can rebuild the vector store, so no sibling may be saved first at an endpoint that gets it refused.
    execute.callsFake(async function (this: { body: unknown }) {
      const body = (typeof this.body === 'string' ? JSON.parse(this.body) : this.body) as Record<string, any>
      const atV1 = String(body.configuration.endpoint).endsWith('/v1')
      return {
        statusCode: 200,
        data: body.configuration.model === 'embed-active' && !atV1
          ? { status: 'healthy', endpoint: `${BASE}/v1` }
          : { status: 'healthy' },
      } as any
    })
    const store = memoryStore({ llm: [], embedding: [], modelRoles: {} } as AIModelsConfig)
    const res: any = {
      headersSent: false, writableEnded: false, writableFinished: false,
      setHeader: () => res, flushHeaders: () => undefined, on: () => res,
      write: () => true,
      end: () => ((res.writableEnded = true), (res.writableFinished = true), res),
      status: () => res, json: () => res,
    }

    await batchAddAIModels(store as any, events, appConfig)(
      {
        headers: {},
        body: {
          modelType: 'embedding',
          provider: 'openAICompatible',
          configuration: { endpoint: BASE, apiKey: 'k' },
          defaultModel: 'embed-active',
          models: ['embed-a', 'embed-b', 'embed-active'].map((model) => ({ model, isMultimodal: false, isReasoning: false })),
        },
        on: () => undefined,
      } as any,
      res,
      () => undefined,
    )

    const sent = sentBodies()
    expect(sent[0]?.configuration.model).to.equal('embed-active')
    expect(sent.slice(1).every((body) => body.configuration.endpoint === `${BASE}/v1`)).to.equal(true)
    const saved = store.snapshot().embedding ?? []
    expect(saved.map((entry) => entry.configuration.endpoint)).to.deep.equal([`${BASE}/v1`, `${BASE}/v1`, `${BASE}/v1`])
    expect(saved.find((entry) => entry.isDefault)?.configuration.model).to.equal('embed-active')
  })
})
