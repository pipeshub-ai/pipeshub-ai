/// <reference types="mocha" />
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'

import * as cmConfig from '../../../../src/modules/configuration_manager/config/config'
import * as encryptorModule from '../../../../src/libs/encryptor/encryptor'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'
import * as accessLogModule from '../../../../src/libs/middlewares/access-log.middleware'
import { Logger } from '../../../../src/libs/services/logger.service'
import { updateAIModelProvider } from '../../../../src/modules/configuration_manager/controller/cm_controller'
import { isRateLimitOnlyUpdate } from '../../../../src/modules/configuration_manager/utils/ai-model-rate-limit'
import { AIModelsConfig } from '../../../../src/modules/configuration_manager/types/ai-models.types'

// Saving a limit must work while the provider is limiting requests, so a save that changes only `rateLimit` is
// stored without the health check. Every other change keeps today's path and today's answer.

const appConfig = { aiBackend: 'http://ai.internal', cmBackend: 'http://cm.internal' } as any
const limit = { requestsPerMinute: 3000, tokensPerMinute: 1000000 }
const throttled = { statusCode: 429, data: { status: 'error', message: 'The provider is limiting requests right now' } }
const healthy = { statusCode: 200, data: { status: 'healthy' } }
const inUse = { statusCode: 400, data: { status: 'not healthy', error: 'vectors from another model are stored' } }

const entry = (modelKey: string, model: string, isDefault: boolean, rateLimit?: unknown) => ({
  provider: 'openAI',
  modelKey,
  connectionId: 'conn-1',
  isDefault,
  isMultimodal: false,
  isReasoning: false,
  configuration: { model, apiKey: 'sk-stored', ...(rateLimit === undefined ? {} : { rateLimit }) },
})
const seed = (): AIModelsConfig => ({
  embedding: [entry('emb-1', 'text-embedding-3-small', true, limit), entry('emb-2', 'text-embedding-3-large', false)],
  modelRoles: {},
})

const memoryStore = (initial: AIModelsConfig, afterFirstRead?: (document: AIModelsConfig) => AIModelsConfig) => {
  let stored: string = `encrypted:${JSON.stringify(initial)}`
  let reads = 0
  return {
    snapshot: (): AIModelsConfig => JSON.parse(stored.replace(/^encrypted:/, '')) as AIModelsConfig,
    async get<T>(): Promise<T | null> {
      const answer = stored
      // Another request saves after this one has read, before it writes.
      if (++reads === 1 && afterFirstRead) {
        stored = `encrypted:${JSON.stringify(afterFirstRead(JSON.parse(answer.replace(/^encrypted:/, '')) as AIModelsConfig))}`
      }
      return answer as T | null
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
const events = { start: async () => undefined, stop: async () => undefined, publishEvent: async () => undefined } as any

describe('AI model rateLimit: a sign-in the stored model leaves unsaid', () => {
  for (const [provider, keyed, keyless] of [
    ['azureOpenAI', 'apiKey', 'entraId'],
    ['vertexAI', 'serviceAccount', 'applicationDefault'],
  ] as const) {
    it(`reads ${keyed} sent for a ${provider} model saved without authMethod as no change`, () => {
      const stored = { ...entry('k', 'm', false), provider } as any
      const update = (authMethod: string) => ({
        configuration: { ...stored.configuration, authMethod, rateLimit: limit },
        isDefault: false,
        isMultimodal: false,
        isReasoning: false,
      })

      expect(isRateLimitOnlyUpdate(stored, update(keyed))).to.equal(true)
      expect(isRateLimitOnlyUpdate(stored, update(keyless))).to.equal(false)
    })
  }
})

describe('AI model rateLimit: the health check on update', () => {
  let probe: sinon.SinonStub
  let answer: { statusCode: number; data: unknown }

  /** Health checks the update sent: the single-model probe and the takeover check. */
  const checks = () => probe.getCalls().map((call) => (call.thisValue as { uri: string }).uri)

  beforeEach(() => {
    answer = throttled
    sinon.stub(cmConfig, 'loadConfigurationManagerConfig').returns({ algorithm: 'aes-256-gcm', secretKey: 'a'.repeat(64) } as any)
    sinon.stub(encryptorModule.EncryptionService, 'getInstance').returns({
      encrypt: (value: string) => `encrypted:${value}`,
      decrypt: (value: string) => value.replace(/^encrypted:/, ''),
    } as any)
    probe = sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async () => answer as any)
  })
  afterEach(() => sinon.restore())

  const update = async (
    store: ReturnType<typeof memoryStore>,
    modelKey: string,
    configuration: Record<string, unknown>,
    isDefault: boolean,
  ) => {
    const res = jsonResponse()
    const next = sinon.stub()
    await updateAIModelProvider(store as any, events, appConfig)(
      {
        headers: {},
        params: { modelType: 'embedding', modelKey },
        body: { provider: 'openAI', configuration, isDefault },
        user: { userId: 'u1', orgId: 'o1' },
      } as any,
      res,
      next,
    )
    return { res, next }
  }
  const limitOf = (store: ReturnType<typeof memoryStore>, key: string) =>
    store.snapshot().embedding?.find((m) => m.modelKey === key)?.configuration.rateLimit

  it('saves a rateLimit-only edit without posting a health check, while the provider answers 429', async () => {
    const store = memoryStore(seed())
    const { res } = await update(store, 'emb-1', { model: 'text-embedding-3-small', rateLimit: { requestsPerMinute: 600 } }, true)
    expect(res.statusCode).to.equal(200)
    expect(checks()).to.deep.equal([])
    expect(limitOf(store, 'emb-1')).to.deep.equal({ requestsPerMinute: 600 })
  })

  it('refuses a rateLimit-only save when another request changed the active embedding model after it was read', async () => {
    const store = memoryStore(seed(), (document) => ({
      ...document,
      embedding: (document.embedding ?? []).map((m) => ({ ...m, isDefault: m.modelKey === 'emb-2' })),
    }))
    const mark = sinon.spy(accessLogModule, 'markRequestError')
    const warn = sinon.stub(Logger.prototype, 'warn')
    const { res, next } = await update(store, 'emb-1', { model: 'text-embedding-3-small', rateLimit: { requestsPerMinute: 600 } }, true)
    // answered here in the documented 409 shape ({status, message}), not through the error middleware,
    // so the route marks the access line and logs the refusal itself, without any stored value
    expect(next.called).to.equal(false)
    expect(mark.calledOnceWith(res, 'conflict')).to.equal(true)
    const refusal = warn.getCalls().filter((call) => call.args[0] === 'ai_model.rate_limit_save.conflict')
    expect(refusal).to.have.length(1)
    expect(refusal[0]!.args[1]).to.deep.equal({
      model_type: 'embedding',
      provider: 'openAI',
      reason: 'active_embedding_changed',
    })
    expect(res.statusCode).to.equal(409)
    expect(res.body).to.deep.equal({
      status: 'error',
      message: 'The embedding model changed while this was being saved. Reload it and try again.',
    })
    expect(checks()).to.deep.equal([]) // no probe was run, and none could have approved a re-activation
    const after = store.snapshot().embedding ?? []
    expect(after.find((m) => m.modelKey === 'emb-2')?.isDefault).to.equal(true) // the other request's choice stands
    expect(after.find((m) => m.modelKey === 'emb-1')?.isDefault).to.equal(false)
    expect(limitOf(store, 'emb-1')).to.deep.equal(limit)
  })

  it('does the same for a model that is not the active one, and for clearing the limit', async () => {
    const store = memoryStore(seed())
    const first = await update(store, 'emb-2', { model: 'text-embedding-3-large', rateLimit: limit }, false)
    expect(first.res.statusCode).to.equal(200)
    const cleared = await update(store, 'emb-1', { model: 'text-embedding-3-small', rateLimit: null }, true)
    expect(cleared.res.statusCode).to.equal(200)
    expect(checks()).to.deep.equal([])
    expect([limitOf(store, 'emb-1'), limitOf(store, 'emb-2')]).to.deep.equal([null, limit])
  })

  it('still posts the health check, and returns its answer, when the edit also changes the model', async () => {
    const store = memoryStore(seed())
    const { res } = await update(store, 'emb-1', { model: 'text-embedding-3-large', rateLimit: { requestsPerMinute: 600 } }, true)
    expect(checks()).to.have.length(1)
    expect(checks()[0]).to.match(/\/health-check\/embedding$/)
    expect(res.statusCode).to.equal(429)
    expect(limitOf(store, 'emb-1')).to.deep.equal(limit)
  })

  it('still posts it when the edit also retypes a credential', async () => {
    const store = memoryStore(seed())
    const { res } = await update(store, 'emb-1', { model: 'text-embedding-3-small', apiKey: 'sk-new', rateLimit: { requestsPerMinute: 600 } }, true)
    expect(checks()).to.have.length(1)
    expect(res.statusCode).to.equal(429)
  })

  it('still posts it when nothing changes (not a limit edit at all)', async () => {
    const store = memoryStore(seed())
    await update(store, 'emb-1', { model: 'text-embedding-3-small', rateLimit: limit }, true)
    await update(store, 'emb-1', { model: 'text-embedding-3-small' }, true)
    expect(checks()).to.have.length(2)
  })

  it('still posts it when the edit flips isDefault (the model that embeds hands over)', async () => {
    const store = memoryStore(seed())
    const { res } = await update(store, 'emb-1', { model: 'text-embedding-3-small', rateLimit: { requestsPerMinute: 600 } }, false)
    expect(checks()[0]).to.match(/\/health-check\/embedding$/)
    expect(res.statusCode).to.equal(429)
    expect(store.snapshot().embedding?.find((m) => m.modelKey === 'emb-1')?.isDefault).to.equal(true)
  })

  it('still posts it when the edit activates the model (becomesActive), and sends the flag', async () => {
    const store = memoryStore(seed())
    answer = healthy
    const { res } = await update(store, 'emb-2', { model: 'text-embedding-3-large', rateLimit: limit }, true)
    expect(checks().filter((uri) => /\/health-check\/embedding$/.test(uri))).to.have.length(1)
    const body = JSON.parse((probe.getCall(0).thisValue as { body: string }).body)
    expect(body.becomesActive).to.equal(true)
    expect(res.statusCode).to.equal(200)
  })

  it('still posts it when two stored models are both marked default and the edit makes the second one the active model', async () => {
    const store = memoryStore({
      embedding: [entry('emb-1', 'text-embedding-3-small', true, limit), entry('emb-2', 'text-embedding-3-large', true)],
      modelRoles: {},
    })
    const { res } = await update(store, 'emb-2', { model: 'text-embedding-3-large', rateLimit: { requestsPerMinute: 600 } }, true)
    expect(checks().length).to.be.greaterThan(0)
    expect(res.statusCode).to.equal(429)
  })

  it('still answers a change the "embedding in use" guard refuses with that refusal', async () => {
    const store = memoryStore(seed())
    answer = inUse
    const { res } = await update(store, 'emb-1', { model: 'text-embedding-3-large', rateLimit: { requestsPerMinute: 600 } }, true)
    expect(checks()).to.have.length(1)
    expect(res.statusCode).to.equal(400)
    expect(res.body.error.message).to.equal(
      'This model is embedding your indexed content. Delete the embeddings in Labs first, then change or delete the model and re-embed.',
    )
    expect(limitOf(store, 'emb-1')).to.deep.equal(limit)
  })

  describe('isRateLimitOnlyUpdate', () => {
    const stored = entry('emb-1', 'm', true, limit) as any
    const same = { isDefault: true, isMultimodal: false, isReasoning: false, contextLength: null }

    it('is true only when rateLimit is the one difference', () => {
      expect(isRateLimitOnlyUpdate(stored, { ...same, configuration: { model: 'm', apiKey: 'sk-stored', rateLimit: null } })).to.equal(true)
      expect(isRateLimitOnlyUpdate(stored, { ...same, configuration: { model: 'm', apiKey: 'sk-stored' } })).to.equal(true)
      expect(isRateLimitOnlyUpdate(stored, { ...same, configuration: { model: 'm', apiKey: 'sk-stored', rateLimit: limit } })).to.equal(false)
      expect(isRateLimitOnlyUpdate(stored, { ...same, configuration: { model: 'n', apiKey: 'sk-stored', rateLimit: null } })).to.equal(false)
      expect(isRateLimitOnlyUpdate(stored, { ...same, isMultimodal: true, configuration: { model: 'm', apiKey: 'sk-stored', rateLimit: null } })).to.equal(false)
      expect(isRateLimitOnlyUpdate(stored, { ...same, contextLength: 8192, configuration: { model: 'm', apiKey: 'sk-stored', rateLimit: null } })).to.equal(false)
    })
  })
})
