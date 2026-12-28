import 'reflect-metadata'
import { requireChatModelForRunIn } from '../../../../src/modules/enterprise_search/utils/default-chat-model'
import { expect } from 'chai'
import sinon from 'sinon'
import { Request, Response } from 'express'
import { Container } from 'inversify'
import * as configUtil from '../../../../src/modules/configuration_manager/utils/util'
import {
  fillDefaultChatModel,
  pickDefaultChatModel,
  recordAnsweringModel,
  requireChatModel,
} from '../../../../src/modules/enterprise_search/utils/default-chat-model'
import {
  conversationExtensions,
  useConversationExtensions,
} from '../../../../src/modules/enterprise_search/services/conversation/conversation-extensions'
import { SetupRequiredError } from '../../../../src/libs/errors/setup-required.error'
import { extractModelInfo } from '../../../../src/modules/enterprise_search/utils/utils'
import { FAIL_FAST_CACHE_TIMEOUT_MS } from '../../../../src/libs/services/cache/fail-fast-cache'
import { Logger } from '../../../../src/libs/services/logger.service'
import { settlesAt } from '../../../helpers/settles-at'
import type { KeyValueStoreService } from '../../../../src/libs/services/keyValueStore.service'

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
      sinon.stub(configUtil, 'readStoredAiModelsConfig').resolves({
        llm: [llm({ modelKey: 'other', isDefault: true }), llm({ modelKey: 'picked', configuration: { model: 'a, b' } })],
      })

      for (const named of [{ modelKey: 'picked' }, { modelKey: 'picked', modelName: 'b' }, { modelName: 'b' }]) {
        expect(await run({ query: 'hi', ...named })).to.deep.equal({ query: 'hi', ...named })
      }
    })

    it('records the model that answers, not a made-up or removed one the chat names', async () => {
      sinon.stub(configUtil, 'readStoredAiModelsConfig').resolves({
        llm: [
          llm({ modelKey: 'multi', configuration: { model: 'a, b' } }),
          llm({ modelKey: 'main', isDefault: true }),
          llm({ modelKey: 'third', configuration: { model: 'c, d' } }),
        ],
      })
      // The backend answers an unknown model with the default, wherever it is in the list.
      const standIn = { query: 'hi', modelKey: 'main', modelName: 'gpt-4o', modelProvider: 'azureOpenAI' }
      const madeUp = { modelName: 'no-such-model', modelFriendlyName: 'No such', modelProvider: 'nobody' }

      expect(await run({ query: 'hi', modelKey: 'gone', ...madeUp })).to.deep.equal(standIn)
      expect(await run({ query: 'hi', ...madeUp })).to.deep.equal(standIn)
      // The key is right and only the name is not: that entry answers with its first model.
      expect(await run({ query: 'hi', modelKey: 'third', ...madeUp })).to.deep.equal({
        query: 'hi', modelKey: 'third', modelName: 'c', modelProvider: 'azureOpenAI',
      })
      const own = { query: 'hi', modelKey: 'gone', modelAccountId: 'users/me/x' }
      expect(await run({ ...own })).to.deep.equal(own)
    })

    it("leaves a name alone when the build reads its models its own way", async () => {
      const container = withStore()
      container.bind('AiModelsReader').toConstantValue(async () => ({ llm: [llm({ modelKey: 'org-default' })] }))
      expect(await run({ query: 'hi', modelKey: 'special' }, container)).to.deep.equal({ query: 'hi', modelKey: 'special' })
    })

    it('lets a build with its own reader say which model stands in', async () => {
      const before = conversationExtensions()
      const standInModel = sinon.stub()
      useConversationExtensions({
        routes: {
          ...before.routes,
          aiModelsReader: () => () => Promise.resolve({ llm: [llm({ modelKey: 'main' })] }),
          standInModel,
        },
      })
      const sent = { query: 'hi', modelKey: 'gone', modelFriendlyName: 'Gone' }
      try {
        standInModel.callsFake((_kv, _req, standIn) => Promise.resolve(standIn))
        expect(await run({ ...sent })).to.deep.equal({
          query: 'hi', modelKey: 'main', modelName: 'gpt-4o', modelProvider: 'azureOpenAI',
        })
        standInModel.resolves(null)
        expect(await run({ ...sent })).to.deep.equal(sent)
        standInModel.rejects(new Error('down'))
        expect(await run({ ...sent })).to.deep.equal(sent)

        // Asked only when the list lacks the name.
        standInModel.resetHistory()
        await run({ query: 'hi', modelKey: 'main' })
        await run({ query: 'hi' })
        expect(standInModel.called).to.be.false
      } finally {
        useConversationExtensions(before)
      }
    })

    it('refuses a chat that names a model when none is set up', async () => {
      sinon.stub(configUtil, 'readStoredAiModelsConfig').resolves({ llm: [] })
      const next = sinon.spy()

      await fillDefaultChatModel(withStore())({ body: { query: 'hi', modelKey: 'gone' } } as never, {} as never, next)

      expect(next.firstCall.args[0]).to.have.property('statusCode', 424)
    })

    it('still lets the chat through when the model settings cannot be read', async () => {
      sinon.stub(configUtil, 'readStoredAiModelsConfig').rejects(new Error('kv down'))

      const body = await run({ query: 'hi' })

      expect(body).to.deep.equal({ query: 'hi' })
    })

    it('lets the chat through within 250 ms when the settings store hangs (Redis paused)', async () => {
      sinon.stub(configUtil, 'readStoredAiModelsConfig').returns(new Promise(() => undefined))
      const warn = sinon.stub(Logger.prototype, 'warn')

      const body = await settlesAt(FAIL_FAST_CACHE_TIMEOUT_MS, () => run({ query: 'hi' }))

      expect(body).to.deep.equal({ query: 'hi' })
      // A slow store reads as `timeout` in the log, not as a fault of our own code.
      sinon.assert.calledWith(
        warn,
        'Could not read the default chat model; the AI backend will choose it',
        { error_class: 'timeout' },
      )
    })

    it('refuses a chat with SETUP_REQUIRED when the org has no chat model', async () => {
      for (const stored of [null, { llm: [] }, { embedding: [{}] }]) {
        sinon.restore()
        sinon.stub(configUtil, 'readStoredAiModelsConfig').resolves(stored)
        const next = sinon.spy()

        await fillDefaultChatModel(withStore())({ body: { query: 'hi' } } as never, {} as never, next)

        const [error] = next.firstCall.args as [SetupRequiredError]
        expect(error).to.be.instanceOf(SetupRequiredError)
        expect(error.statusCode).to.equal(424)
        expect(error.code).to.equal('SETUP_REQUIRED')
        expect(error.publicDetails).to.deep.equal({ missing: ['llm'] })
      }
    })

    it("reads the models through the build's reader when it has one", async () => {
      const stored = sinon.stub(configUtil, 'readStoredAiModelsConfig').resolves(null)
      const before = conversationExtensions()
      useConversationExtensions({
        routes: {
          ...conversationExtensions().routes,
          aiModelsReader: () => () => Promise.resolve({ llm: [llm({ modelKey: 'inherited' })] }),
        },
      })
      try {
        const body = await run({ query: 'hi' })

        expect(body.modelKey).to.equal('inherited')
        expect(stored.called).to.be.false
      } finally {
        useConversationExtensions(before)
      }
    })

    // A Slack call can reach the route with no org bound: the hydrated caller on req.user names the org.
    it("gives the build's reader the caller's org", async () => {
      const reader = sinon.stub().resolves({ llm: [llm({ modelKey: 'k' })] })
      const before = conversationExtensions()
      useConversationExtensions({ routes: { ...conversationExtensions().routes, aiModelsReader: () => reader } })
      try {
        const req = { body: { query: 'hi' }, user: { orgId: 'org-a' } } as unknown as Request
        await fillDefaultChatModel(withStore())(req, {} as never, sinon.spy())
        await requireChatModel({} as never)(req, {} as never, sinon.spy())

        expect(reader.args.map((args) => args[1])).to.deep.equal(['org-a', 'org-a'])
      } finally {
        useConversationExtensions(before)
      }
    })
  })

  describe('requireChatModel', () => {
    const kv = {} as never
    const call = async () => {
      const next = sinon.spy()
      await requireChatModel(kv)({} as never, {} as never, next)
      return next.firstCall.args[0] as unknown
    }

    it('lets an agent run through when the org has a chat model', async () => {
      sinon.stub(configUtil, 'readStoredAiModelsConfig').resolves({ llm: [llm({ modelKey: 'k' })] })
      expect(await call()).to.equal(undefined)
    })

    it('refuses an agent run with SETUP_REQUIRED when the org has none', async () => {
      sinon.stub(configUtil, 'readStoredAiModelsConfig').resolves({ llm: [] })
      expect(await call()).to.be.instanceOf(SetupRequiredError)
    })

    it('lets an agent run through when the settings cannot be read', async () => {
      sinon.stub(configUtil, 'readStoredAiModelsConfig').rejects(new Error('kv down'))
      expect(await call()).to.equal(undefined)
    })
  })

  describe('recordAnsweringModel', () => {
    for (const [when, store] of [
      ['the settings cannot be read', {} as KeyValueStoreService],
      ['the build has no models store', undefined],
    ] as const) {
      it(`answers the agent chat with the name as sent when ${when}`, async () => {
        const read = sinon.stub(configUtil, 'readStoredAiModelsConfig').rejects(new Error('kv down'))
        const handler = sinon.stub().resolves()
        const req = { body: { query: 'hi', modelKey: 'gone' } } as Request

        await recordAnsweringModel(store)(handler)(req, {} as Response, () => undefined)

        sinon.assert.calledOnceWithExactly(handler, req, sinon.match.any, sinon.match.func)
        expect(req.body).to.deep.equal({ query: 'hi', modelKey: 'gone' })
        expect(read.called).to.equal(store !== undefined)
      })
    }
  })
})

describe('requireChatModelForRunIn', () => {
  beforeEach(() => {
    sinon.stub(configUtil, 'readStoredAiModelsConfig').resolves({ llm: [] })
  })
  afterEach(() => sinon.restore())

  const run = async (body: Record<string, unknown>) => {
    const container = {
      isBound: () => true,
      get: () => ({ get: async () => null }),
    }
    let passed: unknown = 'not called'
    await requireChatModelForRunIn(container as never)(
      { body, user: undefined } as never,
      {} as never,
      (error?: unknown) => { passed = error },
    )
    return passed
  }

  it('refuses a run on the org model while there is none', async () => {
    expect(await run({ query: 'hi' })).to.have.property('statusCode', 424)
  })

  it('lets a run on its own model account, or answering a run, through', async () => {
    expect(await run({ modelAccountId: 'users/me/anthropic' })).to.equal(undefined)
    expect(await run({ answers: 'run-1' })).to.equal(undefined)
  })
})

describe('chat gate and a model account of its own', () => {
  beforeEach(() => {
    sinon.stub(configUtil, 'readStoredAiModelsConfig').resolves({ llm: [] })
  })
  afterEach(() => sinon.restore())

  it('lets a chat turn on its own model account through without an org model', async () => {
    const body = { query: 'hi', modelAccountId: 'users/me/anthropic' }
    const next = sinon.spy()
    const container = new Container()
    container.bind('KeyValueStoreService').toConstantValue({})
    await fillDefaultChatModel(container)({ body } as never, {} as never, next)
    expect(next.firstCall.args[0]).to.equal(undefined)
    expect(body).to.not.have.property('modelKey')
  })
})
