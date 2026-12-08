import { expect } from 'chai'
import sinon from 'sinon'
import * as userAdminService from '../../../src/modules/user_management/services/user-admin.service'
import * as orgUtils from '../../../src/modules/user_management/utils/org.utils'
import { registerAppUpstreams } from '../../../src/modules/tokens_manager/config/config'
import { registerUpstreams } from '../../../src/libs/http/upstream-call'
import { FakeBackend, buildConfig } from '../tokens_manager/routes/connectors-http-harness'
import {
  ADMIN,
  MemoryKvStore,
  call,
  cloudLlm,
  localEntry,
  seedModels,
  serve,
  storedModels,
  withSecretKey,
  type Served,
} from './support/ai-mode-http'

// The stored AI mode lives in the same document as the models. Every route that writes that document must keep it,
// and the bulk save must keep the role assignments too: a writer that rebuilt the document from its own body would
// silently put a Private org back on cloud.

const CONNECTION = '3f2b8c1e-9a4d-4c7b-8e2f-1a2b3c4d5e6f'
const AI_MODE = { mode: 'cpu', overrides: { webSearch: true }, contractVersion: 1, appliedPreset: { diffHash: 'sha256:00', at: '2026-12-01T00:00:00.000Z', by: ADMIN } }
const ROLES = { indexing: { modelType: 'llm', modelKey: 'mk-local' } }

describe('AI mode is kept by every write to the AI models document', function () {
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
    for (const path of ['/api/v1/health-check/llm', '/api/v1/llm-health-check', '/api/v1/embedding-health-check', '/api/v1/model-endpoint-check']) {
      backend.on('POST', path, { status: 200, body: { status: 'healthy' } })
    }
    backend.on('GET', '/api/v1/agent/model-usage/mk-1', { status: 200, body: { success: true, agents: [] } })
    sinon.stub(userAdminService, 'isUserOrgAdmin').resolves(true)
    sinon.stub(orgUtils, 'findActiveOrgById').resolves({ accountType: 'business' } as never)
    kv = new MemoryKvStore()
    seedModels(kv, {
      llm: [{ ...cloudLlm('mk-1', true), connectionId: CONNECTION }, cloudLlm('mk-2'), localEntry('mk-local')],
      embedding: [],
      modelRoles: ROLES,
      aiMode: AI_MODE,
    })
    s = await serve(kv, backend.url)
  })
  afterEach(async () => {
    await s.close()
    registerUpstreams({})
    sinon.restore()
  })

  const WRITERS: Array<[string, string, unknown]> = [
    ['PUT', '/ai-models/roles', { roles: { indexing: { modelType: 'llm', modelKey: 'mk-2' } } }],
    ['PUT', `/ai-models/connections/${CONNECTION}/credentials`, { configuration: { apiKey: 'sk-rotated' } }],
    ['PUT', `/ai-models/connections/${CONNECTION}/identity-forwarding`, { enabled: true }],
    ['POST', '/ai-models/providers/batch', { modelType: 'llm', provider: 'openAI', configuration: { apiKey: 'sk-new' }, models: [{ model: 'gpt-4.1' }] }],
    ['POST', '/ai-models/providers', { modelType: 'llm', provider: 'openAI', configuration: { model: 'gpt-4o-mini', apiKey: 'sk-new' } }],
    ['PUT', '/ai-models/providers/llm/mk-2', { provider: 'openAI', configuration: { model: 'gpt-4o-mini', apiKey: 'sk-new' } }],
    ['PUT', '/ai-models/default/llm/mk-2', undefined],
    ['DELETE', '/ai-models/providers/llm/mk-1', undefined],
    ['POST', '/aiModelsConfig', { llm: [{ provider: 'openAI', configuration: { model: 'gpt-4o', apiKey: 'sk-new' } }] }],
  ]

  for (const [method, path, body] of WRITERS) {
    it(`${method} ${path} keeps the stored mode`, async () => {
      const r = await call(s, method, path, body)
      expect(r.status, r.text.slice(0, 300)).to.be.oneOf([200, 201])
      expect(storedModels(kv).aiMode).to.deep.equal(AI_MODE)
    })
  }

  it('POST /aiModelsConfig keeps the role assignments, and replaces only the model lists', async () => {
    const r = await call(s, 'POST', '/aiModelsConfig', { llm: [{ provider: 'openAI', configuration: { model: 'gpt-4o', apiKey: 'sk-new' } }] })
    expect(r.status, r.text).to.equal(200)
    const doc = storedModels(kv)
    expect(doc.modelRoles).to.deep.equal(ROLES)
    expect(doc.llm.map((m: { configuration: { model: string } }) => m.configuration.model)).to.deep.equal(['gpt-4o'])
    expect(doc.embedding).to.deep.equal([])
  })

  it('POST /aiModelsConfig refuses a body that sets the mode', async () => {
    const r = await call(s, 'POST', '/aiModelsConfig', { llm: [], aiMode: { mode: 'cloud', overrides: {}, contractVersion: 1 } })
    expect(r.status, r.text).to.equal(400)
    expect(storedModels(kv).aiMode).to.deep.equal(AI_MODE)
  })

  it('POST /aiModelsConfig refuses a body that sets the role assignments', async () => {
    const r = await call(s, 'POST', '/aiModelsConfig', { llm: [], modelRoles: {} })
    expect(r.status, r.text).to.equal(400)
    expect(storedModels(kv).modelRoles).to.deep.equal(ROLES)
  })
})
