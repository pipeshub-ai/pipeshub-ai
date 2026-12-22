import { expect } from 'chai'
import sinon from 'sinon'
import * as userAdminService from '../../../src/modules/user_management/services/user-admin.service'
import { computeDiff, applyRepoints, docDigest, diffHash } from '../../../src/modules/ai_mode/preview'
import { envGuard } from '../../helpers/env-guard'
import { FakeBackend } from '../tokens_manager/routes/connectors-http-harness'
import { MemoryKvStore, call, cloudLlm, localEntry, seedModels, serve, storedModels, withSecretKey, type Served } from './support/ai-mode-http'
import { configPaths } from '../../../src/modules/configuration_manager/paths/paths'

// The preview says what choosing a mode would change: which defaults and roles move to a local model, which entries
// calls will refuse, which settings change and how soon. The save applies exactly this diff, so it must be
// deterministic and computed from the stored document alone.

const CLOUD = { mode: 'cloud' as const, overrides: {} }
const CPU = { mode: 'cpu' as const, overrides: {} }
const entry = (modelKey: string, provider = 'openAI') => ({ ...cloudLlm(modelKey), provider })

describe('AI mode preview: the re-point rule', () => {
  it('moves a cloud llm default to the first local entry by modelKey, and lists every cloud entry as refused', () => {
    const doc: any = { llm: [cloudLlm('mk-cloud', true), localEntry('mk-local-b'), localEntry('mk-local-a')], embedding: [] }
    const diff = computeDiff(doc, CLOUD, CPU)
    expect(diff.defaults).to.deep.equal([{ modelType: 'llm', from: 'mk-cloud', to: 'mk-local-a' }])
    expect(diff.blocked).to.deep.equal([{ modelType: 'llm', modelKey: 'mk-cloud', name: 'cloud mk-cloud', reason: 'not_local' }])
    expect(diff.unresolved).to.deep.equal([])
    expect(diff.roles).to.deep.equal([])
  })

  it('leaves a local default where it is', () => {
    const doc: any = { llm: [cloudLlm('mk-cloud'), localEntry('mk-local-b', true), localEntry('mk-local-a')] }
    expect(computeDiff(doc, CLOUD, CPU).defaults).to.deep.equal([])
  })

  it('reads the first entry as the default when none is marked', () => {
    const doc: any = { llm: [cloudLlm('mk-cloud'), localEntry('mk-local')] }
    expect(computeDiff(doc, CLOUD, CPU).defaults).to.deep.equal([{ modelType: 'llm', from: 'mk-cloud', to: 'mk-local' }])
  })

  it('never moves the embedder, even when a local embedding entry exists', () => {
    const doc: any = { llm: [localEntry('mk-local', true)], embedding: [{ ...cloudLlm('emb-cloud', true) }, localEntry('emb-local')] }
    const diff = computeDiff(doc, CLOUD, CPU)
    expect(diff.defaults).to.deep.equal([])
    expect(diff.unresolved).to.deep.equal([])
  })

  it('moves the other health-checkable types, and lists one with no local entry as unresolved', () => {
    const doc: any = {
      llm: [localEntry('mk-local', true)],
      // Ollama serves only chat and embedding; a self-hosted OpenAI-compatible server serves the other types.
      tts: [{ ...entry('tts-cloud'), isDefault: true }, { ...localEntry('tts-local'), provider: 'openAICompatible' }],
      stt: [{ ...entry('stt-cloud'), isDefault: true }],
      decision: [{ ...entry('dec-cloud'), isDefault: true }, { ...localEntry('dec-local'), provider: 'openAICompatible' }],
      imageGeneration: [{ ...entry('img-cloud'), isDefault: true }],
    }
    const diff = computeDiff(doc, CLOUD, CPU)
    expect(diff.defaults).to.deep.equal([
      { modelType: 'tts', from: 'tts-cloud', to: 'tts-local' },
      { modelType: 'decision', from: 'dec-cloud', to: 'dec-local' },
    ])
    expect(diff.unresolved).to.deep.equal([
      { modelType: 'imageGeneration', role: null, modelKey: 'img-cloud', reason: 'no_local_model' },
      { modelType: 'stt', role: null, modelKey: 'stt-cloud', reason: 'no_local_model' },
    ])
  })

  it('never re-points slm, ocr, reasoning or multiModal: a cloud default there is unresolved even beside a local entry', () => {
    const doc: any = { llm: [localEntry('mk-local', true)] }
    for (const type of ['slm', 'ocr', 'reasoning', 'multiModal']) doc[type] = [{ ...entry(`${type}-cloud`), isDefault: true }, localEntry(`${type}-local`)]
    const diff = computeDiff(doc, CLOUD, CPU)
    expect(diff.defaults).to.deep.equal([])
    expect(diff.unresolved.map((u) => [u.modelType, u.role, u.modelKey, u.reason])).to.deep.equal([
      ['ocr', null, 'ocr-cloud', 'not_local'],
      ['slm', null, 'slm-cloud', 'not_local'],
      ['reasoning', null, 'reasoning-cloud', 'not_local'],
      ['multiModal', null, 'multiModal-cloud', 'not_local'],
    ])
  })

  it('moves a role by its model type: to where the type default lands, or unresolved', () => {
    const doc: any = {
      llm: [cloudLlm('mk-cloud', true), localEntry('mk-local')],
      slm: [{ ...entry('slm-cloud'), isDefault: true }],
      tts: [{ ...entry('tts-cloud'), isDefault: true }],
      modelRoles: {
        indexing: { modelType: 'llm', modelKey: 'mk-cloud' },
        summary: { modelType: 'slm', modelKey: 'slm-cloud' },
        speech: { modelType: 'tts', modelKey: 'tts-cloud' },
        local: { modelType: 'llm', modelKey: 'mk-local' },
        gone: { modelType: 'llm', modelKey: 'deleted' },
      },
    }
    const diff = computeDiff(doc, CLOUD, CPU)
    expect(diff.roles).to.deep.equal([{ role: 'indexing', from: 'mk-cloud', to: 'mk-local' }])
    expect(diff.unresolved.filter((u) => u.role !== null)).to.deep.equal([
      { modelType: 'tts', role: 'speech', modelKey: 'tts-cloud', reason: 'no_local_model' },
      { modelType: 'slm', role: 'summary', modelKey: 'slm-cloud', reason: 'not_local' },
    ])
  })

  it('does not count a local declaration on a public endpoint as local', () => {
    const doc: any = { llm: [cloudLlm('mk-cloud', true), localEntry('mk-fake', false, 'https://api.openai.com/v1')] }
    const diff = computeDiff(doc, CLOUD, CPU)
    expect(diff.defaults).to.deep.equal([])
    expect(diff.blocked.map((b) => b.modelKey)).to.deep.equal(['mk-cloud', 'mk-fake'])
  })

  it('moves nothing when the target is cloud: only the policy changes', () => {
    const doc: any = { llm: [cloudLlm('mk-cloud', true), localEntry('mk-local')], modelRoles: { indexing: { modelType: 'llm', modelKey: 'mk-cloud' } } }
    const diff = computeDiff(doc, CPU, CLOUD)
    expect([diff.roles, diff.defaults, diff.blocked, diff.unresolved]).to.deep.equal([[], [], [], []])
    expect(diff.policy.find((p) => p.key === 'locality')).to.deep.equal({ key: 'locality', from: 'local_only', to: 'any', liveness: 'live' })
  })

  it('lists each policy change at its dotted path with its liveness', () => {
    const diff = computeDiff({} as any, CLOUD, { mode: 'cpu', overrides: { 'indexing.classify': true, rerankTopN: 40 } })
    const byKey = Object.fromEntries(diff.policy.map((p) => [p.key, p]))
    expect(byKey['locality']).to.deep.equal({ key: 'locality', from: 'any', to: 'local_only', liveness: 'live' })
    expect(byKey['webSearchDefault']).to.deep.equal({ key: 'webSearchDefault', from: true, to: false, liveness: 'live' })
    expect(byKey['retrieval.rerankTopN']).to.include({ to: 40, liveness: 'live' })
    expect(byKey['indexing.classify'], 'unchanged from cloud').to.equal(undefined)
    expect(byKey['indexing.ner']).to.deep.equal({ key: 'indexing.ner', from: true, to: false, liveness: 'live_per_record' })
    expect(diff.policy.map((p) => p.key)).to.deep.equal([...diff.policy.map((p) => p.key)].sort())
  })

  it('applies a diff without creating or deleting an entry', () => {
    const doc: any = { llm: [cloudLlm('mk-cloud', true), localEntry('mk-local')], modelRoles: { indexing: { modelType: 'llm', modelKey: 'mk-cloud' } } }
    const diff = computeDiff(doc, CLOUD, CPU)
    applyRepoints(doc, diff)
    expect(doc.llm.map((m: any) => [m.modelKey, m.isDefault])).to.deep.equal([['mk-cloud', false], ['mk-local', true]])
    expect(doc.modelRoles.indexing).to.deep.equal({ modelType: 'llm', modelKey: 'mk-local' })
  })

  it('names the same document and diff with the same hash, and another document with another', () => {
    const doc: any = { llm: [cloudLlm('mk-cloud', true), localEntry('mk-local')] }
    const a = computeDiff(doc, CLOUD, CPU)
    const b = computeDiff(JSON.parse(JSON.stringify(doc)), CLOUD, CPU)
    expect(diffHash(a, docDigest('x'), CPU)).to.equal(diffHash(b, docDigest('x'), CPU))
    expect(diffHash(a, docDigest('x'), CPU)).to.not.equal(diffHash(a, docDigest('y'), CPU))
    // The same diff for other requested overrides (24 is cpu's own rerankTopN) stores other settings: another hash.
    expect(diffHash(a, docDigest('x'), CPU)).to.not.equal(diffHash(a, docDigest('x'), { mode: 'cpu', overrides: { rerankTopN: 24 } }))
  })
})

describe('AI mode preview over HTTP', function () {
  this.timeout(30000)
  withSecretKey()
  const env = envGuard()
  const backend = new FakeBackend()
  let kv: MemoryKvStore
  let s: Served

  before(() => backend.start())
  after(() => backend.stop())
  beforeEach(async () => {
    env.snapshot()
    process.env.PIPESHUB_PRIVATE_AI_MODES = 'true'
    delete process.env.PIPESHUB_AI_MODE
    delete process.env.PIPESHUB_BLOCK_PRIVATE_ADDRESSES
    sinon.stub(userAdminService, 'isUserOrgAdmin').resolves(true)
    kv = new MemoryKvStore()
    seedModels(kv, { llm: [cloudLlm('mk-cloud', true), localEntry('mk-local')], embedding: [] })
    s = await serve(kv, backend.url)
  })
  afterEach(async () => {
    await s.close()
    sinon.restore()
    env.restore()
  })

  const preview = (body: unknown) => call(s, 'POST', '/ai-mode/preview', body)

  it('answers the diff, its hash and the digest of the stored document, and writes nothing', async () => {
    const before = kv.values.get(configPaths.aiModels)
    const r = await preview({ mode: 'cpu', overrides: {}, contractVersion: 1 })
    expect(r.status, r.text).to.equal(200)
    expect(r.json.diff.defaults).to.deep.equal([{ modelType: 'llm', from: 'mk-cloud', to: 'mk-local' }])
    expect(r.json.docDigest).to.equal(docDigest(before))
    expect(r.json.diffHash).to.equal(diffHash(r.json.diff, r.json.docDigest, { mode: 'cpu', overrides: {} }))
    expect(kv.values.get(configPaths.aiModels)).to.equal(before)
    expect(r.text).to.not.contain('sk-mk-cloud-secret')
  })

  it('answers the same hash twice, and another once the document changed', async () => {
    const a = await preview({ mode: 'cpu', overrides: {}, contractVersion: 1 })
    const b = await preview({ mode: 'cpu', overrides: {}, contractVersion: 1 })
    expect(a.json.diffHash).to.equal(b.json.diffHash)
    seedModels(kv, { ...storedModels(kv), modelRoles: {} })
    const c = await preview({ mode: 'cpu', overrides: {}, contractVersion: 1 })
    expect(c.json.diff).to.deep.equal(a.json.diff)
    expect(c.json.diffHash).to.not.equal(a.json.diffHash)
  })

  it('refuses a mode whose card is blocked, with its reasons', async () => {
    seedModels(kv, { llm: [cloudLlm('mk-cloud', true)], embedding: [cloudLlm('emb-cloud', true)] })
    const r = await preview({ mode: 'cpu', overrides: {}, contractVersion: 1 })
    expect(r.status, r.text).to.equal(409)
    expect(r.json.error.code).to.equal('AI_MODE_CARD_BLOCKED')
    expect(r.json.error.details.reasons).to.deep.equal(['NO_LOCAL_LLM', 'EMBEDDING_NOT_LOCAL'])
  })

  it('reads a store with no embedding entry as the built-in local embedder', async () => {
    seedModels(kv, { llm: [localEntry('mk-local', true)] })
    const r = await preview({ mode: 'gpu_small', overrides: {}, contractVersion: 1 })
    expect(r.status, r.text).to.equal(200)
  })

  const INVALID: Array<[string, unknown]> = [
    ['an unknown mode', { mode: 'turbo', overrides: {}, contractVersion: 1 }],
    ['an unknown override', { mode: 'cpu', overrides: { nope: true }, contractVersion: 1 }],
    ['an override of the wrong type', { mode: 'cpu', overrides: { webSearch: 'yes' }, contractVersion: 1 }],
    ['an override out of range', { mode: 'cpu', overrides: { keepMax: 31 }, contractVersion: 1 }],
    ['a Private-only override in cloud', { mode: 'cloud', overrides: { reasoning: 'on' }, contractVersion: 1 }],
    ['webSearch in cloud', { mode: 'cloud', overrides: { webSearch: true }, contractVersion: 1 }],
    ['promptProfile in cloud', { mode: 'cloud', overrides: { promptProfile: 'standard' }, contractVersion: 1 }],
    ['rerankTopN in cloud', { mode: 'cloud', overrides: { rerankTopN: 8 }, contractVersion: 1 }],
    ['keepMax in cloud', { mode: 'cloud', overrides: { keepMax: 5 }, contractVersion: 1 }],
    ['overrides that are not an object', { mode: 'cpu', overrides: [], contractVersion: 1 }],
    ['no contract version', { mode: 'cpu', overrides: {} }],
    ['a key the request does not have', { mode: 'cpu', overrides: {}, contractVersion: 1, stored: true }],
  ]
  for (const [name, body] of INVALID) {
    it(`refuses ${name} with a 400`, async () => {
      const r = await preview(body)
      expect(r.status, r.text).to.equal(400)
    })
  }
})
