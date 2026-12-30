/// <reference types="mocha" />
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'

import * as cmConfig from '../../../../src/modules/configuration_manager/config/config'
import * as encryptorModule from '../../../../src/libs/encryptor/encryptor'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'
import { batchAddAIModels } from '../../../../src/modules/configuration_manager/controller/ai_models_batch.controller'
import {
  addAIModelProvider,
  createAIModelsConfig,
  getAvailableModelsByType,
  updateAIModelProvider,
} from '../../../../src/modules/configuration_manager/controller/cm_controller'
import { stripAiModelSecrets } from '../../../../src/modules/configuration_manager/utils/maskConfigSecrets'
import {
  batchAddModelsRequestSchema,
  configurationSchema,
} from '../../../../src/modules/configuration_manager/validator/validators'

// A model has a level or a typed effort of its own: setting one must never leave the other behind, or the model runs
// with an effort nobody sees in its settings.

const appConfig = { aiBackend: 'http://ai.internal', cmBackend: 'http://cm.internal' } as any
const events = { start: async () => undefined, stop: async () => undefined, publishEvent: async () => undefined } as any

const memoryStore = (configuration: Record<string, unknown>) => {
  const entry = { provider: 'openAICompatible', modelKey: 'k1', isDefault: true, isReasoning: true, isMultimodal: false, configuration }
  let stored = `encrypted:${JSON.stringify({ llm: [entry], modelRoles: {} })}`
  return {
    models: () => JSON.parse(stored.replace(/^encrypted:/, '')).llm as { configuration: Record<string, unknown> }[],
    get: async () => stored as any,
    compareAndSet: async (_key: string, expected: unknown, next: unknown) => {
      if (stored !== expected) return false
      stored = next as string
      return true
    },
  }
}
const response = () => {
  const res: any = { statusCode: 200, body: undefined }
  res.status = (code: number) => ((res.statusCode = code), res)
  res.json = (body: unknown) => ((res.body = body), res)
  res.setHeader = res.on = res.write = res.end = res.flushHeaders = () => res
  return res
}

describe('AI model customReasoningEffort', () => {
  let probe: sinon.SinonStub
  const checked = () => probe.getCalls().map((call) => JSON.parse((call.thisValue as { body: string }).body))

  beforeEach(() => {
    sinon.stub(cmConfig, 'loadConfigurationManagerConfig').returns({ algorithm: 'aes-256-gcm', secretKey: 'a'.repeat(64) } as any)
    sinon.stub(encryptorModule.EncryptionService, 'getInstance').returns({
      encrypt: (value: string) => `encrypted:${value}`,
      decrypt: (value: string) => value.replace(/^encrypted:/, ''),
    } as any)
    probe = sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: { status: 'healthy' } } as any)
  })
  afterEach(() => sinon.restore())

  const base = { model: 'm', apiKey: 'sk', endpoint: 'https://models.example.com/v1' }
  const efforts = ({ defaultReasoningEffort, customReasoningEffort }: Record<string, unknown>) => 
    JSON.parse(JSON.stringify({ defaultReasoningEffort, customReasoningEffort }))

  for (const [name, stored, sent, left] of [
    ['a typed effort replaces a stored level', { defaultReasoningEffort: 'high' }, { customReasoningEffort: 'xhigh' }, { customReasoningEffort: 'xhigh' }],
    ['a level replaces a stored typed effort', { customReasoningEffort: 'xhigh' }, { defaultReasoningEffort: 'low' }, { defaultReasoningEffort: 'low' }],
    ['a blank level goes back to the platform default', { customReasoningEffort: 'xhigh' }, { defaultReasoningEffort: '' }, { defaultReasoningEffort: '' }],
    ['a blank typed effort leaves a stored level', { defaultReasoningEffort: 'low' }, { customReasoningEffort: '' }, { defaultReasoningEffort: 'low', customReasoningEffort: '' }],
    ['an update that names neither keeps it', { customReasoningEffort: 'xhigh' }, {}, { customReasoningEffort: 'xhigh' }],
  ] as const) {
    it(name, async () => {
      const store = memoryStore({ ...base, ...stored })
      const res = response()
      await updateAIModelProvider(store as any, events, appConfig)(
        { headers: {}, params: { modelType: 'llm', modelKey: 'k1' }, body: { provider: 'openAICompatible', configuration: { model: 'm', ...sent } }, user: { userId: 'u', orgId: 'o' } } as any,
        res,
        (error: unknown) => { throw error },
      )
      expect(res.statusCode).to.equal(200)
      const wanted = efforts(left)
      expect(efforts(store.models()[0]!.configuration)).to.deep.equal(wanted)
      const [check] = checked()
      expect(efforts(check.configuration), 'what was checked is what is saved').to.deep.equal(wanted)
      expect(check.checkReasoningEffort).to.equal((sent as Record<string, unknown>).customReasoningEffort ? true : undefined)
    })
  }

  it('is checked as typed when a model is added', async () => {
    await addAIModelProvider(memoryStore(base) as any, events, appConfig)(
      { headers: {}, body: { modelType: 'llm', provider: 'openAICompatible', isReasoning: true, configuration: { ...base, model: 'n', customReasoningEffort: 'xhigh' } }, user: { userId: 'u', orgId: 'o' } } as any,
      response(),
      (error: unknown) => { throw error },
    )
    expect(checked()[0].checkReasoningEffort).to.equal(true)
  })

  it('is checked as typed when the whole configuration is saved, and the mark is not stored', async () => {
    const store = memoryStore(base)
    const entry = (configuration: Record<string, unknown>) => ({ provider: 'openAICompatible', isReasoning: true, configuration: { ...base, ...configuration } })
    await createAIModelsConfig(store as any, events, appConfig)(
      { headers: {}, body: { llm: [entry({ customReasoningEffort: 'xhigh' }), entry({ defaultReasoningEffort: 'low' })] }, user: { userId: 'u', orgId: 'o' } } as any,
      response(),
      (error: unknown) => { throw error },
    )
    expect(checked()[0].map((sent: Record<string, unknown>) => sent.checkReasoningEffort)).to.deep.equal([true, undefined])
    expect(store.models()).to.have.length(2)
    expect(JSON.stringify(store.models())).not.to.contain('checkReasoningEffort')
  })

  it('gives each model of a batch its own effort, whatever the shared settings hold', async () => {
    const store = memoryStore(base)
    const model = (id: string, configuration?: Record<string, unknown>) => ({ model: id, isMultimodal: false, isReasoning: true, ...(configuration ? { configuration } : {}) })
    await batchAddAIModels(store as any, events, appConfig)(
      {
        headers: {},
        on: () => undefined,
        body: {
          modelType: 'llm',
          provider: 'openAICompatible',
          configuration: { apiKey: 'sk', endpoint: base.endpoint, customReasoningEffort: 'xhigh' },
          models: [model('a'), model('b', { defaultReasoningEffort: 'low' }), model('c', { defaultReasoningEffort: '', customReasoningEffort: 'minimal' })],
        },
      } as any,
      response(),
      (error: unknown) => { throw error },
    )
    const saved = Object.fromEntries(store.models().map(({ configuration }) => [configuration.model, efforts(configuration)]))
    expect(saved.a).to.deep.equal({ customReasoningEffort: 'xhigh' })
    expect(saved.b).to.deep.equal({ defaultReasoningEffort: 'low' })
    expect(saved.c).to.deep.equal({ defaultReasoningEffort: '', customReasoningEffort: 'minimal' })
  })

  for (const [stored, top, listed] of [
    [{ customReasoningEffort: ' xhigh ' }, undefined, { customReasoningEffort: 'xhigh' }],
    [{ customReasoningEffort: 'xhigh', defaultReasoningEffort: 'low' }, undefined, { defaultReasoningEffort: 'low' }],
    [{ customReasoningEffort: 'xhigh' }, 'low', { customReasoningEffort: 'xhigh' }],
    [{ customReasoningEffort: 'not one' }, undefined, {}],
    [{}, 'low', { defaultReasoningEffort: 'low' }],
  ] as const) {
    it(`lists ${JSON.stringify(listed)} for ${JSON.stringify(stored)}${top ? ` and top-level ${top}` : ''}`, async () => {
      const store = memoryStore({ ...base, ...stored })
      const document = { llm: [{ ...store.models()[0], defaultReasoningEffort: top }] }
      const res = response()
      await getAvailableModelsByType({ get: async () => `encrypted:${JSON.stringify(document)}` } as any)(
        { params: { modelType: 'llm' }, user: {} } as any, res, (error: unknown) => { throw error },
      )
      expect(efforts(res.body.models[0])).to.deep.equal(listed)
    })
  }

  it('is a setting an admin can read back', () => {
    const shown = stripAiModelSecrets({ provider: 'p', configuration: { ...base, customReasoningEffort: 'xhigh' } } as any) as any
    expect(shown.configuration).to.deep.equal({ model: 'm', customReasoningEffort: 'xhigh' })
  })

  const batch = (configuration: Record<string, unknown>) =>
    batchAddModelsRequestSchema.safeParse({
      body: { modelType: 'llm', provider: 'p', configuration: {}, models: [{ model: 'a', configuration }] },
    }).success
  const single = (configuration: Record<string, unknown>) => configurationSchema.safeParse({ model: 'm', ...configuration }).success
  for (const [value, ok] of [
    ['xhigh', true], ['Deep-Think_2.0', true], ['8000', true], ['', true], [null, true],
    ['none', false], [' xhigh ', false], [' ', false], ['None', false], ['very high', false], ['x'.repeat(33), false], ['-high', false], [7, false],
  ] as const) {
    it(`${ok ? 'takes' : 'refuses'} ${JSON.stringify(value)}`, () => {
      expect(single({ customReasoningEffort: value })).to.equal(ok)
      expect(batch({ customReasoningEffort: value })).to.equal(ok)
    })
  }

  it('refuses a level and a typed effort together', () => {
    for (const parse of [single, batch]) {
      expect(parse({ defaultReasoningEffort: 'low', customReasoningEffort: 'xhigh' })).to.equal(false)
      expect(parse({ defaultReasoningEffort: '', customReasoningEffort: 'xhigh' })).to.equal(true)
    }
  })
})
