import { expect } from 'chai'
import sinon from 'sinon'
import * as edition from '../../../src/edition'
import * as userAdminService from '../../../src/modules/user_management/services/user-admin.service'
import { configPaths } from '../../../src/modules/configuration_manager/paths/paths'
import {
  InvalidDeploymentModeError,
  deploymentFloor,
  privateEndpointsBlocked,
  privateModesAvailable,
} from '../../../src/modules/ai_mode/release-switch'
import { envGuard } from '../../helpers/env-guard'
import { aiModeSection } from '../../../src/modules/agent-harness/domain/ai-mode-pin'
import { FakeBackend } from '../tokens_manager/routes/connectors-http-harness'
import { schemaErrors } from './support/spec-schemas'
import { MemoryKvStore, call, cloudLlm, localEntry, seedModels, serve, sseEvents, storedModels, withSecretKey, type Served } from './support/ai-mode-http'

// Two deployment settings decide what an admin may choose: the release switch (PIPESHUB_PRIVATE_AI_MODES, off by
// default) offers the Private modes, and the deployment floor (PIPESHUB_AI_MODE) names a Private mode the deployment
// never reads as cloud. With the switch off the API still reports a stored Private mode honestly.

describe('AI mode deployment settings', () => {
  it('offers the Private modes only when the switch is on (off by default)', () => {
    expect(privateModesAvailable({})).to.equal(false)
    expect(privateModesAvailable({ PIPESHUB_PRIVATE_AI_MODES: '' })).to.equal(false)
    expect(privateModesAvailable({ PIPESHUB_PRIVATE_AI_MODES: 'false' })).to.equal(false)
    for (const on of ['true', '1', 'yes', 'on', ' TRUE ']) {
      expect(privateModesAvailable({ PIPESHUB_PRIVATE_AI_MODES: on }), on).to.equal(true)
    }
  })

  it('refuses to start reading an unrecognised switch value under the hardened profile', () => {
    expect(() => privateModesAvailable({ PIPESHUB_PRIVATE_AI_MODES: 'maybe', PIPESHUB_HARDENED: 'true' })).to.throw()
  })

  it('reads the floor: empty or cloud is none, a Private mode is that mode', () => {
    expect(deploymentFloor({})).to.equal(null)
    expect(deploymentFloor({ PIPESHUB_AI_MODE: '' })).to.equal(null)
    expect(deploymentFloor({ PIPESHUB_AI_MODE: 'cloud' })).to.equal(null)
    expect(deploymentFloor({ PIPESHUB_AI_MODE: 'cpu' })).to.equal('cpu')
    expect(deploymentFloor({ PIPESHUB_AI_MODE: ' gpu_large ' })).to.equal('gpu_large')
  })

  it('throws on a floor that names no mode, instead of reading it as cloud', () => {
    for (const value of ['CPU', 'gpu', 'private', 'local']) {
      expect(() => deploymentFloor({ PIPESHUB_AI_MODE: value }), value).to.throw(InvalidDeploymentModeError)
    }
  })

  it('reads the private-address switch the way the endpoint check does', () => {
    expect(privateEndpointsBlocked({})).to.equal(false)
    expect(privateEndpointsBlocked({ PIPESHUB_BLOCK_PRIVATE_ADDRESSES: 'false' })).to.equal(false)
    for (const on of ['true', '1', 'yes', 'on']) expect(privateEndpointsBlocked({ PIPESHUB_BLOCK_PRIVATE_ADDRESSES: on })).to.equal(true)
  })
})

describe('GET and refusals of the AI mode, by deployment setting', function () {
  this.timeout(30000)
  withSecretKey()
  const env = envGuard()
  const backend = new FakeBackend()
  let kv: MemoryKvStore
  let s: Served
  const READY = { llm: [localEntry('mk-local', true)], embedding: [] }

  before(() => backend.start())
  after(() => backend.stop())
  beforeEach(async () => {
    env.snapshot()
    delete process.env.PIPESHUB_PRIVATE_AI_MODES
    delete process.env.PIPESHUB_AI_MODE
    delete process.env.PIPESHUB_BLOCK_PRIVATE_ADDRESSES
    sinon.stub(userAdminService, 'isUserOrgAdmin').resolves(true)
    kv = new MemoryKvStore()
    s = await serve(kv, backend.url)
  })
  afterEach(async () => {
    await s.close()
    sinon.restore()
    env.restore()
  })

  const get = async () => {
    const r = await call(s, 'GET', '/ai-mode')
    expect(r.status, r.text).to.equal(200)
    // Every answer, including a fresh install's nulls, is one the published schema admits.
    expect(schemaErrors('AiModeState', r.json), r.text).to.equal(null)
    return r.json
  }
  const states = (body: any) => Object.fromEntries(Object.entries(body.cards).map(([mode, card]: [string, any]) => [mode, card.state]))

  it('a fresh install: cloud by default, Private cards hidden, nothing stored', async () => {
    const body = await get()
    expect(body).to.deep.include({ stored: null, deploymentFloor: null, privateModesAvailable: false, contractVersion: 1, custom: false })
    expect(body.effective).to.deep.equal({ mode: 'cloud', source: 'default', degraded: false, clampedFrom: null })
    expect(states(body)).to.deep.equal({ cloud: 'current', cpu: 'hidden', gpu_small: 'hidden', gpu_large: 'hidden' })
  })

  it('with the switch off, still reports a stored Private mode as current', async () => {
    seedModels(kv, { ...READY, aiMode: { mode: 'gpu_small', overrides: {}, contractVersion: 1 } })
    const body = await get()
    expect(body.effective).to.include({ mode: 'gpu_small', source: 'stored' })
    expect(body.stored).to.deep.equal({ mode: 'gpu_small', overrides: {}, contractVersion: 1 })
    expect(states(body)).to.deep.equal({ cloud: 'available', cpu: 'hidden', gpu_small: 'current', gpu_large: 'hidden' })
  })

  it('with the switch on: an available Private card says its llm is not checked yet, a blocked one says why', async () => {
    process.env.PIPESHUB_PRIVATE_AI_MODES = 'true'
    // Calls go to a cloud model: choosing a Private card moves them to the local one and checks it first.
    seedModels(kv, { llm: [cloudLlm('mk-cloud', true), localEntry('mk-local')], embedding: [] })
    let body = await get()
    expect(body.cards.cpu).to.deep.equal({ state: 'available', reasons: ['LLM_HEALTH_UNKNOWN'] })
    expect(body.cards.cloud).to.deep.equal({ state: 'current', reasons: [] })
    seedModels(kv, { llm: [cloudLlm('mk-cloud', true)], embedding: [cloudLlm('emb', true)] })
    body = await get()
    expect(body.cards.cpu).to.deep.equal({ state: 'blocked', reasons: ['NO_LOCAL_LLM', 'EMBEDDING_NOT_LOCAL'] })
  })

  it('blocks every Private card while private addresses are refused', async () => {
    process.env.PIPESHUB_PRIVATE_AI_MODES = 'true'
    process.env.PIPESHUB_BLOCK_PRIVATE_ADDRESSES = 'true'
    seedModels(kv, READY)
    const body = await get()
    for (const mode of ['cpu', 'gpu_small', 'gpu_large']) expect(body.cards[mode]).to.deep.equal({ state: 'blocked', reasons: ['PRIVATE_ENDPOINTS_BLOCKED'] })
  })

  it('the floor beats a stored cloud mode, and the cloud card is blocked', async () => {
    process.env.PIPESHUB_AI_MODE = 'cpu'
    seedModels(kv, { ...READY, aiMode: { mode: 'cloud', overrides: {}, contractVersion: 1 } })
    const body = await get()
    expect(body.deploymentFloor).to.equal('cpu')
    expect(body.effective).to.deep.equal({ mode: 'cpu', source: 'env', degraded: false, clampedFrom: null })
    expect(body.cards.cloud).to.deep.equal({ state: 'blocked', reasons: ['BELOW_DEPLOYMENT_FLOOR'] })
    expect(body.cards.cpu.state).to.equal('current')
  })

  it('a stored Private mode above or below the floor is read as stored: the floor only replaces cloud', async () => {
    for (const [floor, stored] of [['cpu', 'gpu_large'], ['gpu_large', 'cpu']]) {
      process.env.PIPESHUB_AI_MODE = floor
      seedModels(kv, { ...READY, aiMode: { mode: stored, overrides: {}, contractVersion: 1 } })
      expect((await get()).effective, `${stored} under ${floor}`).to.include({ mode: stored, source: 'stored' })
    }
  })

  it('answers 500, not cloud, when the floor names no mode', async () => {
    process.env.PIPESHUB_AI_MODE = 'gpu'
    const r = await call(s, 'GET', '/ai-mode')
    expect(r.status, r.text).to.equal(500)
    expect(r.text).to.not.contain('"cloud"')
  })

  it('custom: stored overrides, or a Private mode with a default still on a cloud model', async () => {
    seedModels(kv, { ...READY, aiMode: { mode: 'cloud', overrides: { webSearch: false }, contractVersion: 1 } })
    expect((await get()).custom).to.equal(true)
    seedModels(kv, { llm: [cloudLlm('mk-cloud', true), localEntry('mk-local')], aiMode: { mode: 'cpu', overrides: {}, contractVersion: 1 } })
    expect((await get()).custom).to.equal(true)
    seedModels(kv, { llm: [cloudLlm('mk-cloud', true), localEntry('mk-local')], aiMode: { mode: 'cloud', overrides: {}, contractVersion: 1 } })
    expect((await get()).custom).to.equal(false)
  })

  it('once calls already go to a local model, no Private card says the llm is unchecked', async () => {
    // After a switch whose health check passed the default is the local model: the advice names a move, and there is none.
    process.env.PIPESHUB_PRIVATE_AI_MODES = 'true'
    seedModels(kv, { ...READY, aiMode: { mode: 'cpu', overrides: {}, contractVersion: 1 } })
    const body = await get()
    expect(body.cards.cpu).to.deep.equal({ state: 'current', reasons: [] })
    expect(body.cards.gpu_small).to.deep.equal({ state: 'available', reasons: [] })
    expect(body.cards.gpu_large).to.deep.equal({ state: 'available', reasons: [] })
  })

  it('reports a stored mode this release does not know as unknown, never as cloud', async () => {
    process.env.PIPESHUB_PRIVATE_AI_MODES = 'true'
    seedModels(kv, { ...READY, aiMode: { mode: 'quantum', overrides: {}, contractVersion: 9 } })
    const body = await get()
    expect(body.stored).to.equal(null)
    // Held to the strictest Private mode, as the run pin holds it; no card is current.
    expect(body.effective).to.deep.equal({ mode: 'cpu', source: 'unknown', degraded: true, clampedFrom: null })
    expect(Object.values(states(body))).to.not.include('current')
    expect(body.cards.cloud.state).to.equal('available')
  })

  it('the AI model settings reads pass a stored mode this release does not know through, as the spec allows', async () => {
    const aiMode = { mode: 'quantum', overrides: { fromTheFuture: 1 }, contractVersion: 9 }
    seedModels(kv, { ...READY, aiMode })
    const stored = await call(s, 'GET', '/aiModelsConfig')
    expect(stored.json.aiMode, stored.text).to.deep.equal(aiMode)
    expect(schemaErrors('StoredAIModelsConfig/properties/aiMode', stored.json.aiMode)).to.equal(null)
    const listed = await call(s, 'GET', '/ai-models')
    expect(listed.json.models.aiMode, listed.text).to.deep.equal(aiMode)
    expect(schemaErrors('AIModelsConfig/properties/aiMode', listed.json.models.aiMode)).to.equal(null)
  })

  it('a damaged stored mode reads as unknown too', async () => {
    for (const aiMode of ['cpu', { overrides: {} }, { mode: 7 }]) {
      seedModels(kv, { ...READY, aiMode })
      const body = await get()
      expect(body.effective, JSON.stringify(aiMode)).to.include({ source: 'unknown', mode: 'cpu', degraded: true })
    }
  })

  it('holds a stored mode this release does not know to the strictest Private mode whatever the floor, as the run pin does', async () => {
    process.env.PIPESHUB_PRIVATE_AI_MODES = 'true'
    process.env.PIPESHUB_AI_MODE = 'gpu_large'
    seedModels(kv, { ...READY, aiMode: { mode: 'gpu_future', overrides: {}, contractVersion: 9 } })
    expect(aiModeSection(storedModels(kv), 'gpu_large')).to.deep.equal(aiModeSection({ aiMode: { mode: 'cpu' } }, null))
    expect((await get()).effective).to.deep.equal({ mode: 'cpu', source: 'unknown', degraded: true, clampedFrom: null })
    // The preview starts from that profile too, so it names what gpu_large changes.
    const preview = await call(s, 'POST', '/ai-mode/preview', { mode: 'gpu_large', overrides: {}, contractVersion: 1 })
    expect(preview.status, preview.text).to.equal(200)
    expect(preview.json.diff.policy).to.deep.include({ key: 'retrieval.rerankTopN', from: 24, to: 100, liveness: 'live' })
  })

  it("starts a preview from the floor's own profile, without the stored cloud mode's overrides", async () => {
    process.env.PIPESHUB_PRIVATE_AI_MODES = 'true'
    process.env.PIPESHUB_AI_MODE = 'gpu_large'
    seedModels(kv, { ...READY, aiMode: { mode: 'cloud', overrides: { 'indexing.classify': false }, contractVersion: 1 } })
    const preview = await call(s, 'POST', '/ai-mode/preview', { mode: 'gpu_large', overrides: { 'indexing.classify': false }, contractVersion: 1 })
    expect(preview.status, preview.text).to.equal(200)
    expect(preview.json.diff.policy.find((row: { key: string }) => row.key === 'indexing.classify')).to.deep.include({ from: true, to: false })
  })

  it('a change over a stored mode this release does not know names it in the preview, and lands only with that hash', async () => {
    process.env.PIPESHUB_PRIVATE_AI_MODES = 'true'
    seedModels(kv, { ...READY, aiMode: { mode: 'quantum', overrides: {}, contractVersion: 9 } })
    const preview = await call(s, 'POST', '/ai-mode/preview', { mode: 'cloud', overrides: {}, contractVersion: 1 })
    expect(preview.status, preview.text).to.equal(200)
    expect(preview.json.diff.policy[0]).to.deep.equal({ key: 'mode', from: 'quantum', to: 'cloud', liveness: 'live' })
    // A hash that does not name the replaced mode is refused, and nothing is written.
    const before = kv.values.get(configPaths.aiModels)
    const stale = await call(s, 'PUT', '/ai-mode', { mode: 'cloud', overrides: {}, contractVersion: 1, confirmDiffHash: 'sha256:plain' })
    expect(stale.status, stale.text).to.equal(409)
    expect(stale.json.error.code).to.equal('AI_MODE_DIFF_CHANGED')
    expect(kv.values.get(configPaths.aiModels)).to.equal(before)
    const put = await call(s, 'PUT', '/ai-mode', { mode: 'cloud', overrides: {}, contractVersion: 1, confirmDiffHash: preview.json.diffHash })
    expect(put.status, put.text).to.equal(200)
    expect(sseEvents(put.text).at(-1)).to.deep.include({ event: 'done' })
    expect(storedModels(kv).aiMode).to.include({ mode: 'cloud' })
  })

  describe('refusals before anything is written', () => {
    const put = (body: Record<string, unknown>) => call(s, 'PUT', '/ai-mode', { overrides: {}, contractVersion: 1, confirmDiffHash: 'sha256:any', ...body })
    const unchanged = async (fn: () => Promise<{ status: number; json: any; text: string }>, status: number, code: string) => {
      seedModels(kv, READY)
      const before = kv.values.get(configPaths.aiModels)
      const r = await fn()
      expect(r.status, r.text).to.equal(status)
      expect(r.json.error.code).to.equal(code)
      expect(kv.values.get(configPaths.aiModels)).to.equal(before)
      return r
    }

    it('a Private mode while the switch is off: 403 AI_MODE_NOT_AVAILABLE, on preview and save', async () => {
      await unchanged(() => put({ mode: 'cpu' }), 403, 'AI_MODE_NOT_AVAILABLE')
      await unchanged(() => call(s, 'POST', '/ai-mode/preview', { mode: 'cpu', overrides: {}, contractVersion: 1 }), 403, 'AI_MODE_NOT_AVAILABLE')
    })

    it('another contract version: 409 AI_MODE_CONTRACT_MISMATCH', async () => {
      await unchanged(() => put({ mode: 'cloud', contractVersion: 2 }), 409, 'AI_MODE_CONTRACT_MISMATCH')
    })

    it('cloud below the floor: 409 AI_MODE_BELOW_DEPLOYMENT_FLOOR', async () => {
      process.env.PIPESHUB_AI_MODE = 'cpu'
      await unchanged(() => put({ mode: 'cloud' }), 409, 'AI_MODE_BELOW_DEPLOYMENT_FLOOR')
    })

    it('a blocked card: 409 AI_MODE_CARD_BLOCKED with its reasons', async () => {
      process.env.PIPESHUB_PRIVATE_AI_MODES = 'true'
      process.env.PIPESHUB_BLOCK_PRIVATE_ADDRESSES = 'on'
      const r = await unchanged(() => put({ mode: 'cpu' }), 409, 'AI_MODE_CARD_BLOCKED')
      expect(r.json.error.details.reasons).to.deep.equal(['PRIVATE_ENDPOINTS_BLOCKED'])
    })

    it('an edition that locks the settings: cards locked, a save 409 AI_MODE_SETTINGS_LOCKED', async () => {
      process.env.PIPESHUB_PRIVATE_AI_MODES = 'true'
      sinon.stub(edition, 'aiModeCardBlockers').resolves(['SETTINGS_LOCKED'])
      seedModels(kv, READY)
      const body = await get()
      expect(states(body)).to.deep.equal({ cloud: 'current', cpu: 'locked', gpu_small: 'locked', gpu_large: 'locked' })
      expect(body.cards.cpu.reasons).to.deep.equal(['SETTINGS_LOCKED'])
      await unchanged(() => put({ mode: 'cpu' }), 409, 'AI_MODE_SETTINGS_LOCKED')
    })

    it('a stale preview: 409 AI_MODE_DIFF_CHANGED', async () => {
      process.env.PIPESHUB_PRIVATE_AI_MODES = 'true'
      await unchanged(() => put({ mode: 'cpu', confirmDiffHash: 'sha256:stale' }), 409, 'AI_MODE_DIFF_CHANGED')
      expect(storedModels(kv).aiMode).to.equal(undefined)
    })
  })
})
