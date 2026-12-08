import { expect } from 'chai'
import { canonicalDigest } from '../../../src/libs/utils/canonical-json'
import { aiModelsOutline } from '../../../src/modules/configuration_manager/utils/ai-models-save'

// An AI-model save's audit entry carries a digest of an outline of the document. A save that only changes the AI
// mode must move that digest, or the change would read as "nothing changed"; and the outline must never carry a
// model's configuration, where the keys and endpoints are.

const SECRET = 'sk-audit-canary-91f2'
const models = (aiMode?: unknown) => ({
  llm: [{ modelKey: 'mk-1', provider: 'openAI', isDefault: true, configuration: { model: 'gpt-4o', apiKey: SECRET, endpoint: 'https://x.test' } }],
  modelRoles: { indexing: { modelType: 'llm', modelKey: 'mk-1' } },
  ...(aiMode === undefined ? {} : { aiMode }),
})
const digest = (doc: unknown) => canonicalDigest(aiModelsOutline(doc))

describe('AI models audit digest and the AI mode', () => {
  it('moves when only the mode changes', () => {
    expect(digest(models({ mode: 'cpu', overrides: {}, contractVersion: 1 }))).to.not.equal(digest(models({ mode: 'cloud', overrides: {}, contractVersion: 1 })))
    expect(digest(models({ mode: 'cpu', overrides: {}, contractVersion: 1 }))).to.not.equal(digest(models()))
  })

  it('moves when only the overrides change', () => {
    expect(digest(models({ mode: 'cpu', overrides: { webSearch: true }, contractVersion: 1 }))).to.not.equal(
      digest(models({ mode: 'cpu', overrides: {}, contractVersion: 1 })),
    )
  })

  it('names the mode, its overrides and contract version, not who applied it or when', () => {
    const outline = aiModelsOutline(models({ mode: 'cpu', overrides: { webSearch: true }, contractVersion: 1, appliedPreset: { diffHash: 'sha256:1', at: 'now', by: 'u1' } }))
    expect(outline.aiMode).to.deep.equal({ mode: 'cpu', overrides: { webSearch: true }, contractVersion: 1 })
  })

  it('keeps the digest of a document without a mode as it was', () => {
    expect(aiModelsOutline(models())).to.not.have.property('aiMode')
  })

  it('never carries a configuration value', () => {
    const outline = JSON.stringify(aiModelsOutline(models({ mode: 'cpu', overrides: {}, contractVersion: 1 })))
    expect(outline).to.not.contain(SECRET)
    expect(outline).to.not.contain('https://x.test')
  })
})
