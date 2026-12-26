import 'reflect-metadata'
import { expect } from 'chai'
import http from 'http'
import { AddressInfo } from 'net'
import express from 'express'
import sinon from 'sinon'
import * as cmConfig from '../../../../src/modules/configuration_manager/config/config'
import * as encryptorModule from '../../../../src/libs/encryptor/encryptor'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware'
import { requestContextMiddleware } from '../../../../src/libs/middlewares/request.context'
import { configPaths } from '../../../../src/modules/configuration_manager/paths/paths'
import {
  addAIModelProvider,
  addWebSearchProvider,
  createAIModelsConfig,
  deleteAIModelProvider,
  updateAIModelProvider,
  updateDefaultAIModel,
  updateDefaultWebSearchProvider,
  updateWebSearchProvider,
} from '../../../../src/modules/configuration_manager/controller/cm_controller'

// The AI service's sign-in or admin check answers 503 before any health check runs when it cannot get the caller's
// role from this API (#7148). Every Node relay of a health check passes that on as the service's 503: its sentence,
// and Retry-After. Not as a 500 "check credentials again", and not with the web search fallback sentence.

const SIGN_IN_503 = "We couldn't confirm your sign-in just now. Please try again in a few seconds."
const appConfig = { aiBackend: 'http://ai:8000', cmBackend: 'http://cm:3001' } as any

// What AIServiceCommand.execute returns for it: FastAPI's `{detail}` body, not a health check's `{status, ...}`.
const signIn503 = { statusCode: 503, data: { detail: SIGN_IN_503 }, msg: 'Service Unavailable', headers: { 'retry-after': '5' } }
const healthy = { statusCode: 200, data: { status: 'healthy' } }

const aiModels = {
  llm: [
    { modelKey: 'llm-1', provider: 'openAI', configuration: { model: 'm1', apiKey: 'k' }, isDefault: true },
    { modelKey: 'llm-2', provider: 'openAI', configuration: { model: 'm2', apiKey: 'k' }, isDefault: false },
  ],
  // emb-1 embeds; taking its default off (or deleting it) hands embedding to emb-2, the first in the list.
  embedding: [
    { modelKey: 'emb-2', provider: 'openAI', configuration: { model: 'e2', apiKey: 'k' }, isDefault: false },
    { modelKey: 'emb-1', provider: 'openAI', configuration: { model: 'e1', apiKey: 'k' }, isDefault: true },
  ],
}
const webSearch = {
  providers: [{ provider: 'tavily', providerKey: 'ws-1', configuration: { apiKey: 'k' }, isDefault: false }],
}

/** Answers `signIn503` for the health check whose URL ends with `failing`, a healthy answer for the rest. */
const stubAiService = (failing: string): void => {
  sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(function (this: any) {
    const uri = String(this.uri)
    if (uri.includes('/agent/model-usage/')) return Promise.resolve({ statusCode: 200, data: { success: true, agents: [] } })
    return Promise.resolve(uri.endsWith(failing) ? signIn503 : healthy)
  })
}

// The AI models and web search documents are stored encrypted; plain JSON under the AI models key is refused as unreadable.
const cipher = {
  encrypt: (v: string): string => `aa:bb:${Buffer.from(v).toString('hex')}`,
  decrypt: (v: string): string => Buffer.from(v.split(':')[2] ?? '', 'hex').toString(),
}

const mockRes = (): any => {
  const res: any = { status: sinon.stub(), json: sinon.stub(), setHeader: sinon.stub(), headersSent: false }
  res.status.returns(res)
  res.json.returns(res)
  return res
}

const mockKvs = (): any => ({
  get: sinon.stub().callsFake(async (key: string) =>
    key === configPaths.aiModels ? cipher.encrypt(JSON.stringify(aiModels)) : key === configPaths.webSearch ? cipher.encrypt(JSON.stringify(webSearch)) : null,
  ),
  set: sinon.stub().resolves(),
  compareAndSet: sinon.stub().resolves(true),
})

const mockEvents = (): any => ({ start: sinon.stub().resolves(), publishEvent: sinon.stub().resolves(), stop: sinon.stub().resolves() })

const request = (params: Record<string, string>, body: unknown): any => ({
  headers: { authorization: 'Bearer t' },
  body,
  params,
  query: {},
  user: { userId: 'user-1', orgId: 'org-1' },
})

type Handler = (kvs: any) => (req: any, res: any, next: any) => Promise<void>
const llmBody = { provider: 'openAI', configuration: { model: 'm1', apiKey: 'k' } }

// Each relay spot, with the request that reaches its health check and the check that answers the 503.
const RELAYS: Array<[string, Handler, any, string]> = [
  ['add model', (kvs) => addAIModelProvider(kvs, mockEvents(), appConfig), request({}, { modelType: 'llm', ...llmBody }), '/health-check/llm'],
  ['update model', (kvs) => updateAIModelProvider(kvs, mockEvents(), appConfig), request({ modelType: 'llm', modelKey: 'llm-1' }, llmBody), '/health-check/llm'],
  [
    'update model: the embedding model taking over',
    (kvs) => updateAIModelProvider(kvs, mockEvents(), appConfig),
    request({ modelType: 'embedding', modelKey: 'emb-1' }, { provider: 'openAI', configuration: { model: 'e1' }, isDefault: false }),
    '/embedding-health-check',
  ],
  [
    'delete model: the embedding model taking over',
    (kvs) => deleteAIModelProvider(kvs, mockEvents(), appConfig),
    request({ modelType: 'embedding', modelKey: 'emb-1' }, {}),
    '/embedding-health-check',
  ],
  ['default model', (kvs) => updateDefaultAIModel(kvs, mockEvents(), appConfig), request({ modelType: 'llm', modelKey: 'llm-2' }, {}), '/health-check/llm'],
  [
    'add web search provider',
    (kvs) => addWebSearchProvider(kvs, appConfig),
    request({}, { provider: 'tavily', configuration: { apiKey: 'k' } }),
    '/web-search-health-check',
  ],
  [
    'update web search provider',
    (kvs) => updateWebSearchProvider(kvs, appConfig),
    request({ providerKey: 'ws-1' }, { provider: 'tavily', configuration: { apiKey: 'k2' } }),
    '/web-search-health-check',
  ],
  ['default web search provider', (kvs) => updateDefaultWebSearchProvider(kvs, appConfig), request({ providerKey: 'ws-1' }, {}), '/web-search-health-check'],
  ['default web search provider: DuckDuckGo', (kvs) => updateDefaultWebSearchProvider(kvs, appConfig), request({ providerKey: 'duckduckgo' }, {}), '/web-search-health-check'],
]

describe('Configuration manager: a health check the AI service refused at sign-in is relayed as its 503', () => {
  beforeEach(() => {
    sinon.stub(cmConfig, 'loadConfigurationManagerConfig').returns({ algorithm: 'aes-256-gcm', secretKey: 'a'.repeat(64) } as any)
    sinon.stub(encryptorModule.EncryptionService, 'getInstance').returns(cipher as any)
  })
  afterEach(() => sinon.restore())

  // POST /api/v1/configurationManager/aiModelsConfig: throwUnlessHealthy (llm, embedding, model-endpoint-check).
  for (const [part, route, body] of [
    ['llm', 'llm-health-check', { llm: [{ provider: 'openai', configuration: { model: 'm', apiKey: 'k' } }] }],
    ['embedding', 'embedding-health-check', { embedding: [{ provider: 'openai', configuration: { model: 'e', apiKey: 'k' } }] }],
    ['tts', 'model-endpoint-check', { tts: [{ provider: 'litellmProxy', configuration: { model: 't', endpoint: 'http://tts.example' } }] }],
  ] as const) {
    it(`aiModelsConfig (${part}): 503 with the sign-in sentence and Retry-After, nothing saved`, async () => {
      stubAiService(`/${route}`)
      const kvs = mockKvs()
      kvs.get.resolves(null)
      const next = sinon.stub()

      await createAIModelsConfig(kvs, mockEvents(), appConfig)(request({}, body), mockRes(), next)

      const error = next.firstCall.args[0]
      expect([error.statusCode, error.message, error.metadata?.retryAfter]).to.deep.equal([503, SIGN_IN_503, '5'])
      expect(kvs.compareAndSet.called || kvs.set.called).to.equal(false)
    })
  }

  it("aiModelsConfig: the health check's own 503 keeps its reason", async () => {
    const reason = 'The model provider is not answering right now.'
    sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 503, data: { status: 'error', message: reason, details: { reason: 'breaker open' } } })
    const next = sinon.stub()

    await createAIModelsConfig(mockKvs(), mockEvents(), appConfig)(
      request({}, { llm: [{ provider: 'openai', configuration: { model: 'm', apiKey: 'k' } }] }), mockRes(), next,
    )

    expect([next.firstCall.args[0].statusCode, next.firstCall.args[0].message]).to.deep.equal([503, reason])
  })

  it('aiModelsConfig: a 503 whose detail is not a string is not read as the sign-in refusal (stays 500)', async () => {
    sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 503, data: { detail: { code: 'x' } } })
    const next = sinon.stub()

    await createAIModelsConfig(mockKvs(), mockEvents(), appConfig)(
      request({}, { llm: [{ provider: 'openai', configuration: { model: 'm', apiKey: 'k' } }] }), mockRes(), next,
    )

    expect(next.firstCall.args[0].statusCode).to.equal(500)
  })

  for (const [name, handler, req, failing] of RELAYS) {
    it(`${name}: 503 with the sign-in sentence and Retry-After, nothing answered or saved`, async () => {
      stubAiService(failing)
      const kvs = mockKvs()
      const res = mockRes()
      const next = sinon.stub()

      await handler(kvs)(req, res, next)

      expect(next.calledOnce, 'the error goes to the error middleware').to.equal(true)
      const error = next.firstCall.args[0]
      expect([error.statusCode, error.message, error.metadata?.retryAfter]).to.deep.equal([503, SIGN_IN_503, '5'])
      expect(res.status.called).to.equal(false)
      expect(kvs.compareAndSet.called || kvs.set.called).to.equal(false)
    })
  }

  it('over HTTP: the answer is 503, Retry-After: 5 and the sign-in sentence', async () => {
    stubAiService('/web-search-health-check')
    const app = express()
    app.use(requestContextMiddleware)
    app.use(express.json())
    app.post('/web-search/providers', (req: any, res, next) => {
      req.user = { userId: 'user-1', orgId: 'org-1' }
      void addWebSearchProvider(mockKvs(), appConfig)(req, res, next)
    })
    app.use(ErrorMiddleware.handleError())
    const server = http.createServer((req, res) => void app(req, res))
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
    try {
      const { port } = server.address() as AddressInfo
      const response = await fetch(`http://127.0.0.1:${port}/web-search/providers`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ provider: 'tavily', configuration: { apiKey: 'k' } }),
      })
      const body = (await response.json()) as { error?: { message?: string } }

      expect([response.status, response.headers.get('retry-after'), body.error?.message]).to.deep.equal([503, '5', SIGN_IN_503])
    } finally {
      await new Promise<void>((resolve) => server.close(() => resolve()))
    }
  })
})
