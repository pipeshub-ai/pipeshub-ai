import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import mongoose from 'mongoose'
import { Container } from 'inversify'
import type { NextFunction, Request, RequestHandler, Response, Router } from 'express'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import * as harness from '../../../../src/modules/agent-harness/composition'
import * as configUtil from '../../../../src/modules/configuration_manager/utils/util'
import { createAgentConversationalRouter } from '../../../../src/modules/enterprise_search/routes/es.routes'
import * as defaultChatModel from '../../../../src/modules/enterprise_search/utils/default-chat-model'
import { CONVERSATION_TYPES } from '../../../../src/modules/enterprise_search/services/conversation/conversation.types'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { FakeAIBackend, FakeSSEResponse, InMemoryChatStore, settle } from '../controller/chat-test-harness'
import { AGENT_KEY, ORG, OWNER, appConfig } from '../controller/streaming-flows'
import { markingGuards } from '../helpers/guarded-chat'
import { turnDeps } from '../helpers/turn-deps'

interface RouteLayer {
  route?: { path: string; methods: Record<string, boolean>; stack: Array<{ handle: RequestHandler }> }
}

const pass = (_req: Request, _res: Response, next: NextFunction): void => next()

/**
 * An agent chat that names a model answers with it; one that is not set up is answered by the organization's default
 * (`get_llm_for_chat` in `agent.py`), never by the agent's own. The chat must name the model that answered.
 */
/** Every route an agent answers on. */
const TURN_ROUTES = [
  '/:agentKey/conversations',
  '/:agentKey/conversations/stream',
  '/:agentKey/conversations/:conversationId/messages',
  '/:agentKey/conversations/:conversationId/messages/stream',
  '/:agentKey/conversations/internal/stream',
  '/:agentKey/conversations/internal/:conversationId/messages/stream',
  '/:agentKey/conversations/:conversationId/message/:messageId/regenerate',
]

describe('POST agent chat routes: the model an agent chat is stored with', () => {
  /** The bodies the agent harness was offered: it refuses a model that is not set up, so it must see the name as sent. */
  let offered: Array<Record<string, unknown>>

  beforeEach(() => {
    registerAppUpstreams(appConfig)
    offered = []
    sinon.stub(harness, 'createChatTurnMiddleware').returns(((req, _res, next) => {
      offered.push(structuredClone(req.body as Record<string, unknown>))
      next()
    }) as RequestHandler)
    sinon.stub(configUtil, 'readStoredAiModelsConfig').resolves({
      llm: [
        { modelKey: 'agents-own', provider: 'openAI', configuration: { model: 'own-model' }, isDefault: false },
        { modelKey: 'org-default', provider: 'anthropic', configuration: { model: 'default-model' }, isDefault: true },
      ],
    } as never)
  })
  afterEach(() => {
    registerUpstreams({})
    sinon.restore()
    delete (mongoose.connection as unknown as { readyState?: number }).readyState
  })

  const router = (): Router => {
    const container = new Container()
    container.bind('AuthMiddleware').toConstantValue({ authenticate: pass, scopedTokenValidator: () => pass })
    container.bind('AppConfig').toConstantValue(appConfig)
    container.bind('KeyValueStoreService').toConstantValue({})
    container.bind(CONVERSATION_TYPES.ConversationGuards).toConstantValue(markingGuards())
    container.bind(CONVERSATION_TYPES.ConversationTurnDeps).toConstantValue(
      turnDeps({ agentAccess: { authorizeRun: sinon.stub().resolves({ models: [{ modelKey: 'agents-own' }] }) } }),
    )
    return createAgentConversationalRouter(container)
  }

  const layerOf = (path: string) =>
    (router() as unknown as { stack: RouteLayer[] }).stack.find(
      (l) => l.route?.path === path && l.route.methods['post'] === true,
    )!.route!.stack.map((s) => s.handle)

  /** Runs every handler `POST path` is wired with, the real one included. */
  const send = async (path: string, named: Record<string, unknown>) => {
    const store = new InMemoryChatStore()
    const ai = new FakeAIBackend()
    store.install()
    ai.install()
    ai.reply(/\/api\/v1\/agent\/agent-1\/chat(\/stream)?$/, 200, { answer: 'ok', citations: [], confidence: 'High' })
    const req = {
      method: 'POST',
      headers: { authorization: 'Bearer user-token' },
      header: () => undefined,
      params: { agentKey: AGENT_KEY },
      body: { query: 'What changed in the release?', ...named },
      query: {},
      user: { userId: OWNER, orgId: ORG, email: 'owner@example.com' },
      context: { requestId: 'req-agent-model' },
    }
    const res = new FakeSSEResponse()
    for (const handle of layerOf(path)) {
      const next = sinon.stub()
      await handle(req as never, res as never, next as never)
      expect(next.firstCall?.args[0], String(next.firstCall?.args[0])).to.equal(undefined)
    }
    await settle()
    return { stored: (store.sessions[0] as unknown as { modelInfo: Record<string, unknown> }).modelInfo, ai }
  }

  it('every agent turn route corrects the name in its handler, after the harness', () => {
    const corrected = () => Promise.resolve()
    sinon.stub(defaultChatModel, 'recordAnsweringModel').returns(() => corrected)
    for (const path of TURN_ROUTES) expect(layerOf(path).at(-1), path).to.equal(corrected)
  })

  for (const path of ['/:agentKey/conversations', '/:agentKey/conversations/stream']) {
    describe(path, () => {
      it('names the default model, not the made-up one nor the agent’s own', async () => {
        const madeUp = { modelKey: 'gone', modelName: 'no-such-model', modelProvider: 'nobody', modelFriendlyName: 'No such' }
        const { stored, ai } = await send(path, madeUp)

        expect(stored).to.include({ modelKey: 'org-default', modelName: 'default-model', modelProvider: 'anthropic' })
        expect(stored.modelFriendlyName).to.equal('default-model')
        expect(ai.calls).to.have.length(1)
        for (const body of offered) expect(body).to.include({ modelKey: 'gone', modelName: 'no-such-model' })
      })

      it('keeps a model that is set up', async () => {
        const { stored } = await send(path, { modelKey: 'agents-own', modelName: 'own-model' })
        expect(stored).to.include({ modelKey: 'agents-own', modelName: 'own-model' })
      })

      // The agent's own model answers then, which only the AI backend knows.
      it('names none when the request names none', async () => {
        const { stored } = await send(path, {})
        expect(stored.modelKey).to.equal(undefined)
      })
    })
  }
})
