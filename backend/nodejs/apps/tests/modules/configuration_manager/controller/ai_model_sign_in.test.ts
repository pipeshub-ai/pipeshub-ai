/// <reference types="mocha" />
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { readFileSync } from 'fs'
import { join } from 'path'

import * as cmConfig from '../../../../src/modules/configuration_manager/config/config'
import * as encryptorModule from '../../../../src/libs/encryptor/encryptor'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'
import {
  addAIModelProvider,
  createAIModelsConfig,
  updateAIModelProvider,
} from '../../../../src/modules/configuration_manager/controller/cm_controller'
import {
  batchAddAIModels,
  rotateConnectionCredentials,
} from '../../../../src/modules/configuration_manager/controller/ai_models_batch.controller'
import {
  addProviderRequestSchema,
  updateProviderRequestSchema,
} from '../../../../src/modules/configuration_manager/validator/validators'
import { AIModelsConfig } from '../../../../src/modules/configuration_manager/types/ai-models.types'

// A model that signs in with the server's identity has no key: Node must send it to the check and
// store it without one. The AI service's tests post the same file to the real check.
const CASES: Array<{
  modelType: string
  provider: string
  configuration: Record<string, string>
}> = JSON.parse(
  readFileSync(
    join(__dirname, '../../../../../../python/tests/fixtures/ai_models/keyless_model_requests.json'),
    'utf8',
  ),
)

const appConfig = { aiBackend: 'http://ai.internal', cmBackend: 'http://cm.internal' } as any
const events = { start: async () => undefined, stop: async () => undefined, publishEvent: async () => undefined } as any

const memoryStore = (initial: AIModelsConfig = { llm: [], modelRoles: {} }) => {
  let stored = `encrypted:${JSON.stringify(initial)}`
  return {
    snapshot: (): any => JSON.parse(stored.replace(/^encrypted:/, '')),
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

// What the caller is answered: a refusal goes through the error middleware, which answers its status and message.
const answered = (res: any, next: sinon.SinonStub): { statusCode: number; body: any; refused?: boolean } => {
  const error = next.firstCall?.args[0]
  return error ? { statusCode: error.statusCode, body: { message: error.message }, refused: true } : res
}

const AZURE = CASES[0]!
const VERTEX = CASES[3]!
const KEY_FILE = '{"type":"service_account"}'

const keyed = (provider: string, configuration: Record<string, string>): AIModelsConfig => ({
  llm: [{
    provider,
    modelKey: 'llm-1',
    isDefault: true,
    isMultimodal: false,
    isReasoning: false,
    configuration,
  } as any],
  modelRoles: {},
})

const keyedAzure = () => {
  const rest = withoutSignIn(AZURE.configuration)
  return keyed('azureOpenAI', { ...rest, apiKey: 'k-stored' })
}

const withoutSignIn = (configuration: Record<string, unknown>) =>
  Object.fromEntries(Object.entries(configuration).filter(([key]) => key !== 'authMethod'))

describe('AI models: signing in with the server\'s identity', () => {
  let execute: sinon.SinonStub

  const sentBodies = () =>
    execute.getCalls().map((call) => {
      const body = (call.thisValue as { body: unknown }).body
      return (typeof body === 'string' ? JSON.parse(body) : body) as Record<string, any>
    })

  beforeEach(() => {
    sinon.stub(cmConfig, 'loadConfigurationManagerConfig').returns({ algorithm: 'aes-256-gcm', secretKey: 'a'.repeat(64) } as any)
    sinon.stub(encryptorModule.EncryptionService, 'getInstance').returns({
      encrypt: (value: string) => `encrypted:${value}`,
      decrypt: (value: string) => value.replace(/^encrypted:/, ''),
    } as any)
    execute = sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: { status: 'healthy' } } as any)
  })
  afterEach(() => sinon.restore())

  const request = (body: unknown, params: Record<string, string> = {}) =>
    ({ headers: {}, body, params, user: { userId: 'u1', orgId: 'o1' } }) as any

  const add = async (store: ReturnType<typeof memoryStore>, body: Record<string, unknown>) => {
    await addProviderRequestSchema.parseAsync({ body })
    const res = jsonResponse()
    const next = sinon.stub()
    await addAIModelProvider(store as any, events, appConfig)(request(body), res, next)
    return answered(res, next)
  }

  const update = async (store: ReturnType<typeof memoryStore>, provider: string, configuration: Record<string, unknown>) => {
    const body = { provider, configuration }
    const params = { modelType: 'llm', modelKey: 'llm-1' }
    await updateProviderRequestSchema.parseAsync({ body, params })
    const res = jsonResponse()
    const next = sinon.stub()
    await updateAIModelProvider(store as any, events, appConfig)(request(body, params), res, next)
    return answered(res, next)
  }

  for (const model of CASES) {
    it(`adds a keyless ${model.provider} ${model.modelType} model`, async () => {
      const store = memoryStore()

      const res = await add(store, { ...model })

      expect(res.statusCode, JSON.stringify(res.body)).to.equal(200)
      expect(sentBodies()[0]?.provider).to.equal(model.provider)
      expect(sentBodies()[0]?.configuration).to.deep.equal(model.configuration)
      expect(store.snapshot()[model.modelType][0].configuration).to.deep.equal(model.configuration)
    })
  }

  for (const [model, secret, value] of [
    [AZURE, 'apiKey', 'k-new'],
    [VERTEX, 'serviceAccountJson', KEY_FILE],
  ] as const) {
    it(`refuses a new ${model.provider} model that carries a ${secret} it would never send`, async () => {
      const store = memoryStore()

      const res = await add(store, { ...model, configuration: { ...model.configuration, [secret]: value } })

      expect([res.refused, res.statusCode]).to.deep.equal([true, 400])
      expect(res.body.message).to.contain('a key would not be used')
      expect(execute.called).to.equal(false)
      expect(store.snapshot().llm).to.deep.equal([])
    })

    it(`refuses a ${secret} typed into a keyless ${model.provider} model`, async () => {
      const store = memoryStore(keyed(model.provider, { ...model.configuration }))

      const res = await update(store, model.provider, { model: model.configuration.model, [secret]: value })

      expect([res.refused, res.statusCode]).to.deep.equal([true, 400])
      expect(execute.called).to.equal(false)
      expect(store.snapshot().llm[0].configuration).to.deep.equal(model.configuration)
    })

    it(`drops the stored ${secret} when a ${model.provider} model is switched to the server's identity`, async () => {
      const { authMethod, ...rest } = model.configuration
      const store = memoryStore(keyed(model.provider, { ...rest, [secret]: value }))

      const res = await update(store, model.provider, { model: model.configuration.model, authMethod: authMethod! })

      expect(res.statusCode, JSON.stringify(res.body)).to.equal(200)
      expect(sentBodies()[0]?.configuration).to.deep.equal(model.configuration)
      expect(store.snapshot().llm[0].configuration).to.deep.equal(model.configuration)
    })
  }

  for (const value of [{ type: 'service_account' }, 7]) {
    it(`refuses a serviceAccountJson of type ${typeof value} on a keyless model`, async () => {
      const store = memoryStore()

      const res = await add(store, { ...VERTEX, configuration: { ...VERTEX.configuration, serviceAccountJson: value } })

      expect([res.refused, res.statusCode]).to.deep.equal([true, 400])
      expect(store.snapshot().llm).to.deep.equal([])
    })
  }

  it('lets a keyed model move to a new endpoint by switching to the identity, with nothing to type again', async () => {
    const store = memoryStore(keyedAzure())
    const moved = 'https://other.openai.azure.com/'

    const res = await update(store, 'azureOpenAI', { endpoint: moved, authMethod: 'entraId' })

    expect(res.statusCode, JSON.stringify(res.body)).to.equal(200)
    expect(sentBodies()[0]?.configuration).not.to.have.property('apiKey')
    expect(store.snapshot().llm[0].configuration.endpoint).to.equal(moved)
  })

  it('still keeps the stored key of a keyed model that is edited', async () => {
    const store = memoryStore(keyedAzure())

    await update(store, 'azureOpenAI', { model: AZURE.configuration.model })

    expect(store.snapshot().llm[0].configuration.apiKey).to.equal('k-stored')
  })

  it('gives a batch one sign-in: a single model cannot switch itself to the server\'s identity', async () => {
    const store = memoryStore()
    const res: any = jsonResponse()
    res.on = res.write = res.end = res.flushHeaders = () => res
    const shared = withoutSignIn(AZURE.configuration)

    const next = sinon.stub()
    await batchAddAIModels(store as any, events, appConfig)(
      request({
        modelType: 'llm',
        provider: 'azureOpenAI',
        configuration: { ...shared, apiKey: 'k' },
        models: [{ model: 'gpt-4o', isMultimodal: false, isReasoning: false, configuration: { authMethod: 'entraId' } }],
      }),
      res,
      next,
    )

    expect(sentBodies()[0]?.configuration).not.to.have.property('authMethod')
    expect(store.snapshot().llm[0].configuration).to.include({ apiKey: 'k' })
    expect(store.snapshot().llm[0].configuration).not.to.have.property('authMethod')
  })

  it('refuses a batch that carries a key for the server\'s identity', async () => {
    const res = jsonResponse()
    const next = sinon.stub()

    await batchAddAIModels(memoryStore() as any, events, appConfig)(
      request({
        modelType: 'llm',
        provider: 'azureOpenAI',
        configuration: { ...AZURE.configuration, apiKey: 'k-new' },
        models: [{ model: 'gpt-4o', isMultimodal: false, isReasoning: false }],
      }),
      res,
      next,
    )

    expect(next.firstCall?.args[0]).to.include({ statusCode: 400 })
    expect(execute.called).to.equal(false)
  })

  // Two models of one connection, sharing its key.
  const connection = (second: Record<string, unknown> = {}): AIModelsConfig => {
    const first = { ...keyedAzure().llm![0]!, connectionId: 'c1' }
    return {
      llm: [first, { ...first, modelKey: 'llm-2', isDefault: false, ...second } as any],
      modelRoles: {},
    }
  }

  const saveMeanwhile = (store: ReturnType<typeof memoryStore>, configuration: AIModelsConfig) =>
    execute.callsFake(async () => {
      await store.compareAndSet('aiModels', await store.get(), `encrypted:${JSON.stringify(configuration)}`)
      return { statusCode: 200, data: { status: 'healthy' } }
    })

  const rotate = async (store: ReturnType<typeof memoryStore>) => {
    const res = jsonResponse()
    const next = sinon.stub()
    await rotateConnectionCredentials(store as any, appConfig)(
      request({ configuration: { apiKey: 'k-rotated' } }, { connectionId: 'c1' }),
      res,
      next,
    )
    return answered(res, next)
  }

  for (const [how, before, meanwhile] of [
    ['to the identity', keyedAzure(), keyed('azureOpenAI', { ...AZURE.configuration })],
    ['to a key', keyed('azureOpenAI', { ...AZURE.configuration }), keyedAzure()],
  ] as const) {
    it(`does not save over a model that was switched ${how} while it was being checked`, async () => {
      const store = memoryStore(before)
      saveMeanwhile(store, meanwhile)

      const res = await update(store, 'azureOpenAI', { model: AZURE.configuration.model })

      expect(res.statusCode, JSON.stringify(res.body)).to.equal(409)
      expect(store.snapshot()).to.deep.equal(meanwhile)
    })
  }

  it('gives a model that changes its sign-in a connection of its own, so the others can still rotate', async () => {
    const store = memoryStore(connection())

    await update(store, 'azureOpenAI', { authMethod: 'entraId' })

    const [switched, other] = store.snapshot().llm
    expect(switched.connectionId).to.be.a('string').and.not.equal('c1')
    expect(other.connectionId).to.equal('c1')
    expect((await rotate(store)).statusCode).to.equal(200)
    expect(store.snapshot().llm[1].configuration.apiKey).to.equal('k-rotated')
    expect(store.snapshot().llm[0].configuration).not.to.have.property('apiKey')
  })

  it('keeps the connection of a model whose sign-in does not change', async () => {
    const store = memoryStore(connection())

    await update(store, 'azureOpenAI', { model: AZURE.configuration.model })

    expect(store.snapshot().llm[0].connectionId).to.equal('c1')
  })

  it('refuses to add keyless models to a connection that has a key', async () => {
    const store = memoryStore(connection())
    const res: any = jsonResponse()
    res.on = res.write = res.end = res.flushHeaders = () => res

    const next = sinon.stub()
    await batchAddAIModels(store as any, events, appConfig)(
      request({
        modelType: 'llm',
        provider: 'azureOpenAI',
        connectionId: 'c1',
        configuration: AZURE.configuration,
        models: [{ model: 'gpt-4o', isMultimodal: false, isReasoning: false }],
      }),
      res,
      next,
    )

    expect(next.firstCall?.args[0]).to.include({ statusCode: 400 })
    expect(execute.called).to.equal(false)
    expect(store.snapshot().llm).to.have.length(2)
  })

  it('does not add a keyed model to a new connection whose first model switched to the identity meanwhile', async () => {
    const store = memoryStore()
    const res: any = jsonResponse()
    const written: string[] = []
    res.on = res.end = res.flushHeaders = () => res
    res.write = (chunk: string) => written.push(chunk)
    execute.callsFake(async function (this: { body: unknown }) {
      const body = typeof this.body === 'string' ? JSON.parse(this.body) : (this.body as any)
      if (body.configuration.model === 'second') {
        while (store.snapshot().llm.length === 0) await new Promise((done) => setImmediate(done))
        const next = store.snapshot()
        next.llm[0].configuration = { ...next.llm[0].configuration, authMethod: 'entraId' }
        delete next.llm[0].configuration.apiKey
        await store.compareAndSet('ai', await store.get(), `encrypted:${JSON.stringify(next)}`)
      }
      return { statusCode: 200, data: { status: 'healthy' } } as any
    })

    const next = sinon.stub()
    await batchAddAIModels(store as any, events, appConfig)(
      request({
        modelType: 'llm',
        provider: 'azureOpenAI',
        configuration: { ...withoutSignIn(AZURE.configuration), apiKey: 'k' },
        models: ['first', 'second'].map((model) => ({ model, isMultimodal: false, isReasoning: false })),
      }),
      res,
      next,
    )

    expect(store.snapshot().llm.map((entry: any) => entry.configuration.model)).to.deep.equal(['first'])
    expect(written.join('')).to.include('The connection changed while this model was being checked')
  })

  it('refuses a bulk save that carries a key for the server\'s identity', async () => {
    const res = jsonResponse()
    const next = sinon.stub()

    await createAIModelsConfig(memoryStore() as any, events, appConfig)(
      request({ llm: [{ provider: 'azureOpenAI', configuration: { ...AZURE.configuration, apiKey: 'k' } }] }),
      res,
      next,
    )

    expect(next.firstCall?.args[0]?.message).to.include('a key would not be used')
    expect(execute.called).to.equal(false)
  })

  it('writes no rotated key when a member was switched to the identity during the check', async () => {
    const store = memoryStore(connection())
    const meanwhile = connection({ configuration: { ...AZURE.configuration } })
    saveMeanwhile(store, meanwhile)

    const res = await rotate(store)

    expect([res.refused, res.statusCode]).to.deep.equal([true, 400])
    expect(store.snapshot()).to.deep.equal(meanwhile)
  })
})
