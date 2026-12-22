import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { Request, Response } from 'express'
import { Container } from 'inversify'
import * as configUtil from '../../../../src/modules/configuration_manager/utils/util'
import {
  fillDefaultChatModel,
  pickDefaultChatModel,
} from '../../../../src/modules/enterprise_search/utils/default-chat-model'
import { extractModelInfo } from '../../../../src/modules/enterprise_search/utils/utils'
import { KeyValueStoreService } from '../../../../src/libs/services/keyValueStore.service'
import { FAIL_FAST_CACHE_TIMEOUT_MS } from '../../../../src/libs/services/cache/fail-fast-cache'
import { settlesAt } from '../../../helpers/settles-at'

const llm = (overrides: Record<string, unknown>) => ({
  provider: 'azureOpenAI',
  configuration: { model: 'gpt-4o' },
  isDefault: false,
  ...overrides,
})

describe('enterprise_search/utils/default-chat-model', () => {
  afterEach(() => sinon.restore())

  describe('pickDefaultChatModel', () => {
    it('picks the model marked default', () => {
      const picked = pickDefaultChatModel([
        llm({ modelKey: 'first' }),
        llm({ modelKey: 'chosen', isDefault: true, modelFriendlyName: 'Team GPT' }),
      ])
      expect(picked).to.deep.equal({
        modelKey: 'chosen',
        modelName: 'gpt-4o',
        modelProvider: 'azureOpenAI',
        modelFriendlyName: 'Team GPT',
      })
    })

    it('falls back to the first model, as the AI backend does', () => {
      expect(pickDefaultChatModel([llm({ modelKey: 'first' }), llm({ modelKey: 'second' })])?.modelKey)
        .to.equal('first')
    })

    it('answers with the first name of a multi-model entry, which has no friendly name', () => {
      const picked = pickDefaultChatModel([
        llm({ modelKey: 'k', isDefault: true, modelFriendlyName: 'Many', configuration: { model: ' a , b ' } }),
      ])
      expect(picked).to.deep.equal({ modelKey: 'k', modelName: 'a', modelProvider: 'azureOpenAI' })
    })

    it('returns null when there is no usable model', () => {
      expect(pickDefaultChatModel(undefined)).to.equal(null)
      expect(pickDefaultChatModel([])).to.equal(null)
      expect(pickDefaultChatModel([llm({ modelKey: 'k', configuration: { model: '' } })])).to.equal(null)
      expect(pickDefaultChatModel([llm({})])).to.equal(null)
    })
  })

  describe('fillDefaultChatModel', () => {
    const withStore = (): Container => {
      const container = new Container()
      container.bind('KeyValueStoreService').toConstantValue({} as KeyValueStoreService)
      return container
    }
    const run = async (body: Record<string, unknown>, container = withStore()) => {
      const next = sinon.spy()
      await fillDefaultChatModel(container)({ body } as Request, {} as Response, next)
      expect(next.calledOnceWithExactly()).to.be.true
      return body
    }

    it('records the default model on a chat that names none, in the shape of an explicit pick', async () => {
      sinon.stub(configUtil, 'readStoredAiModelsConfig').resolves({
        llm: [llm({ modelKey: 'default-key', isDefault: true, modelFriendlyName: 'Team GPT' })],
      })

      const body = await run({ query: 'hi', chatMode: 'internal_search' })

      const explicit = extractModelInfo({
        chatMode: 'internal_search',
        modelKey: 'default-key',
        modelName: 'gpt-4o',
        modelProvider: 'azureOpenAI',
        modelFriendlyName: 'Team GPT',
      })
      expect(extractModelInfo(body)).to.deep.equal(explicit)
      expect(explicit.modelKey).to.equal('default-key')
    })

    // A build that keeps each org's models under its own key binds an AiModelsReader; the unscoped key then holds
    // none, so a chat without a model recorded none.
    it('reads the models through the AiModelsReader a build binds, not the unscoped store', async () => {
      const unscoped = sinon.stub(configUtil, 'readStoredAiModelsConfig').resolves(null)
      const container = withStore()
      container.bind('AiModelsReader').toConstantValue(async () => ({
        llm: [llm({ modelKey: 'org-default', isDefault: true, provider: 'anthropic', configuration: { model: 'claude-sonnet-5-5' } })],
      }))

      const body = await run({ query: 'hi', chatMode: 'quick' }, container)

      expect(unscoped.called).to.be.false
      expect(extractModelInfo(body)).to.include({
        modelKey: 'org-default',
        modelName: 'claude-sonnet-5-5',
        modelProvider: 'anthropic',
      })
    })

    it('lets the chat through when the build has no models store', async () => {
      const body = await run({ query: 'hi' }, new Container())

      expect(body).to.deep.equal({ query: 'hi' })
    })

    it('leaves a chat that names its model alone', async () => {
      const read = sinon.stub(configUtil, 'readStoredAiModelsConfig')

      const body = await run({ query: 'hi', modelKey: 'picked' })

      expect(read.called).to.be.false
      expect(body).to.deep.equal({ query: 'hi', modelKey: 'picked' })
    })

    it('still lets the chat through when the model settings cannot be read', async () => {
      sinon.stub(configUtil, 'readStoredAiModelsConfig').rejects(new Error('kv down'))

      const body = await run({ query: 'hi' })

      expect(body).to.deep.equal({ query: 'hi' })
    })

    it('lets the chat through within 250 ms when the settings store hangs (Redis paused)', async () => {
      sinon.stub(configUtil, 'readStoredAiModelsConfig').returns(new Promise(() => undefined))

      const body = await settlesAt(FAIL_FAST_CACHE_TIMEOUT_MS, () => run({ query: 'hi' }))

      expect(body).to.deep.equal({ query: 'hi' })
    })
  })
})
