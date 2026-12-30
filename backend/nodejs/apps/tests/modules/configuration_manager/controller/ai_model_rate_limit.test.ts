/// <reference types="mocha" />
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'

import * as cmConfig from '../../../../src/modules/configuration_manager/config/config'
import * as encryptorModule from '../../../../src/libs/encryptor/encryptor'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'
import { ValidationMiddleware } from '../../../../src/libs/middlewares/validation.middleware'
import { updateAIModelProvider } from '../../../../src/modules/configuration_manager/controller/cm_controller'
import {
  batchAddAIModels,
  rotateConnectionCredentials,
} from '../../../../src/modules/configuration_manager/controller/ai_models_batch.controller'
import { batchAddModelsRequestSchema } from '../../../../src/modules/configuration_manager/validator/validators'
import { AIModelsConfig } from '../../../../src/modules/configuration_manager/types/ai-models.types'

// `configuration.rateLimit`: an update that leaves it out keeps it, an object replaces it as a whole, null clears it,
// the batch route takes it shared and per model, and rotating the credentials keeps it.

const appConfig = { aiBackend: 'http://ai.internal', cmBackend: 'http://cm.internal' } as any
const limit = { requestsPerMinute: 3000, tokensPerMinute: 1000000 }

const memoryStore = (initial?: AIModelsConfig) => {
  let stored: string | null = initial ? `encrypted:${JSON.stringify(initial)}` : null
  return {
    snapshot: (): AIModelsConfig | null => (stored ? (JSON.parse(stored.replace(/^encrypted:/, '')) as AIModelsConfig) : null),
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

const seed = (rateLimit?: unknown): AIModelsConfig => ({
  embedding: [
    {
      provider: 'openAI',
      modelKey: 'emb-1',
      connectionId: 'conn-1',
      isDefault: true,
      isMultimodal: false,
      isReasoning: false,
      configuration: { model: 'text-embedding-3-small', apiKey: 'sk-stored', ...(rateLimit === undefined ? {} : { rateLimit }) },
    },
  ],
  modelRoles: {},
})

const jsonResponse = () => {
  const res: any = { statusCode: 200, body: undefined as unknown }
  res.status = (code: number) => ((res.statusCode = code), res)
  res.json = (body: unknown) => ((res.body = body), res)
  res.setHeader = () => res
  return res
}

const sseResponse = () => {
  const res: any = { headersSent: false, statusCode: 200, writableEnded: false, writableFinished: false }
  res.on = () => res
  res.setHeader = () => res
  res.flushHeaders = () => {
    res.headersSent = true
  }
  res.write = () => true
  res.end = () => {
    res.writableEnded = res.writableFinished = true
    return res
  }
  res.status = (code: number) => ((res.statusCode = code), res)
  res.json = (body: unknown) => ((res.body = body), res)
  return res
}

const events = { start: async () => undefined, stop: async () => undefined, publishEvent: async () => undefined } as any

describe('AI model rateLimit: update, batch and credential rotation', () => {
  let execute: sinon.SinonStub

  beforeEach(() => {
    sinon.stub(cmConfig, 'loadConfigurationManagerConfig').returns({ algorithm: 'aes-256-gcm', secretKey: 'a'.repeat(64) } as any)
    sinon.stub(encryptorModule.EncryptionService, 'getInstance').returns({
      encrypt: (value: string) => `encrypted:${value}`,
      decrypt: (value: string) => value.replace(/^encrypted:/, ''),
    } as any)
    execute = sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: { status: 'healthy' } } as any)
  })
  afterEach(() => sinon.restore())

  const update = async (store: ReturnType<typeof memoryStore>, configuration: Record<string, unknown>) => {
    const res = jsonResponse()
    const next = sinon.stub()
    await updateAIModelProvider(store as any, events, appConfig)(
      {
        headers: {},
        params: { modelType: 'embedding', modelKey: 'emb-1' },
        body: { provider: 'openAI', configuration, isDefault: true },
        user: { userId: 'u1', orgId: 'o1' },
      } as any,
      res,
      next,
    )
    expect(next.called, 'no error').to.equal(false)
    return res
  }
  const storedLimit = (store: ReturnType<typeof memoryStore>) => store.snapshot()?.embedding?.[0]?.configuration.rateLimit

  describe('update', () => {
    it('keeps a stored rateLimit when the update leaves it out', async () => {
      const store = memoryStore(seed(limit))
      const res = await update(store, { model: 'text-embedding-3-large' })
      expect(res.statusCode).to.equal(200)
      expect(storedLimit(store)).to.deep.equal(limit)
      expect(store.snapshot()?.embedding?.[0]?.configuration.model).to.equal('text-embedding-3-large')
    })

    it('replaces the whole object: a sub-key left out is gone', async () => {
      const store = memoryStore(seed(limit))
      await update(store, { model: 'text-embedding-3-small', rateLimit: { requestsPerMinute: 5000 } })
      expect(storedLimit(store)).to.deep.equal({ requestsPerMinute: 5000 })
    })

    it('clears it with null, and the model is returned without a credential', async () => {
      const store = memoryStore(seed(limit))
      const res = await update(store, { model: 'text-embedding-3-small', rateLimit: null })
      expect(storedLimit(store)).to.equal(null)
      expect(JSON.stringify(res.body)).to.not.include('sk-stored')
    })

    it('stores a first limit on a model that never had one', async () => {
      const store = memoryStore(seed())
      await update(store, { model: 'text-embedding-3-small', rateLimit: limit })
      expect(storedLimit(store)).to.deep.equal(limit)
    })

    it('does not touch a stored credential when only the limit is sent', async () => {
      const store = memoryStore(seed())
      await update(store, { model: 'text-embedding-3-small', rateLimit: limit })
      expect(store.snapshot()?.embedding?.[0]?.configuration.apiKey).to.equal('sk-stored')
    })
  })

  describe('batch route', () => {
    const batch = async (store: ReturnType<typeof memoryStore>, body: Record<string, unknown>) => {
      const res = sseResponse()
      await batchAddAIModels(store as any, events, appConfig)(
        { body, headers: {}, on: () => undefined } as any,
        res,
        () => undefined,
      )
    }

    it('applies a shared rateLimit to every model and lets a model override it', async () => {
      const store = memoryStore()
      await batch(store, {
        modelType: 'embedding',
        provider: 'openAI',
        configuration: { apiKey: 'sk', rateLimit: limit },
        models: [
          { model: 'e-a', isMultimodal: false, isReasoning: false },
          { model: 'e-b', isMultimodal: false, isReasoning: false, configuration: { rateLimit: { requestsPerMinute: 60 } } },
          { model: 'e-c', isMultimodal: false, isReasoning: false, configuration: { rateLimit: null } },
        ],
      })
      const byModel = Object.fromEntries((store.snapshot()?.embedding ?? []).map((entry) => [entry.configuration.model, entry.configuration.rateLimit]))
      expect(byModel).to.deep.equal({ 'e-a': limit, 'e-b': { requestsPerMinute: 60 }, 'e-c': null })
    })

    it('refuses a malformed per-model rateLimit with a 400 before the controller runs (the schema, not z.unknown)', async () => {
      const req: any = {
        params: {},
        query: {},
        body: {
          modelType: 'embedding',
          provider: 'openAI',
          configuration: { apiKey: 'sk' },
          models: [{ model: 'e-a', configuration: { rateLimit: { requestsPerMinute: 'many' } } }],
        },
      }
      const next = sinon.stub()
      await ValidationMiddleware.validate(batchAddModelsRequestSchema)(req, {} as any, next)
      const error = next.firstCall.args[0]
      expect(error).to.be.an('error')
      expect(error.statusCode ?? error.status).to.equal(400)
      expect(String(error.message)).to.include('rateLimit.requestsPerMinute must be a whole number')
    })
  })

  describe('credential rotation', () => {
    it('keeps the stored rateLimit on every member of the connection', async () => {
      const store = memoryStore(seed(limit))
      const res = jsonResponse()
      await rotateConnectionCredentials(store as any, appConfig)(
        { params: { connectionId: 'conn-1' }, body: { configuration: { apiKey: 'sk-new' } }, headers: {} } as any,
        res,
        () => undefined,
      )
      expect(res.statusCode).to.equal(200)
      const configuration = store.snapshot()?.embedding?.[0]?.configuration
      expect(configuration?.apiKey).to.equal('sk-new')
      expect(configuration?.rateLimit).to.deep.equal(limit)
      expect(execute.called).to.equal(true)
    })
  })
})
