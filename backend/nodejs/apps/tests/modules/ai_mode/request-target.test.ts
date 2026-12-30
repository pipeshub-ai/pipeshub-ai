import { expect } from 'chai'
import { readFileSync } from 'fs'
import { join } from 'path'
import { builderFor, runsInsidePipesHub, sendsToLocalAddress, targetField } from '../../../src/modules/ai_mode/request-target'
import { entryIsLocal } from '../../../src/modules/ai_mode/preview'
import { assertLocalityDeclarable, revalidateLocality } from '../../../src/modules/ai_mode/locality-declaration'

// Where a model's requests go is decided by its provider first: only a provider whose client sends requests to an
// address the admin sets can be local, and only while that address is private. The table is a byte-identical copy of
// contracts/ai-mode/provider-targets.json, which Python reads too.

const REPO = join(__dirname, '..', '..', '..', '..', '..', '..')
const SOURCE = join(REPO, 'contracts', 'ai-mode', 'provider-targets.json')
const NODE_COPY = join(REPO, 'backend', 'nodejs', 'apps', 'src', 'modules', 'ai_mode', 'provider-targets.json')
const PRIVATE = { endpoint: 'http://10.1.2.3:8000/v1' }
interface EntryCase { modelType: string; provider: string; configuration: Record<string, unknown>; locality?: string; embeddingServer?: string; local: boolean; why: string }
const ENTRY_CASES: EntryCase[] = JSON.parse(readFileSync(join(REPO, 'contracts', 'ai-mode', 'locality-cases.json'), 'utf8')).entryCases

describe('the provider request-target table', () => {
  it('ships a copy byte-identical to contracts/ai-mode/provider-targets.json, imported so the build puts it in dist', () => {
    expect(readFileSync(NODE_COPY).equals(readFileSync(SOURCE)), 'copy the contract over the Node copy').to.equal(true)
    const module = readFileSync(join(REPO, 'backend', 'nodejs', 'apps', 'src', 'modules', 'ai_mode', 'request-target.ts'), 'utf8')
    expect(module).to.match(/^import TABLE from '\.\/provider-targets\.json';$/m)
  })

  it('serves llm, slm, reasoning and multiModal with the chat clients, and no builder for a type it does not know', () => {
    for (const type of ['llm', 'slm', 'reasoning', 'multiModal']) expect(builderFor(type), type).to.equal('chat')
    expect(builderFor('embedding')).to.equal('embedding')
    for (const type of ['ocr', 'video', '', undefined, 7]) expect(builderFor(type), String(type)).to.equal(null)
  })

  it('a provider with a fixed vendor address has no target, whatever its endpoint says', () => {
    for (const provider of ['anthropic', 'gemini', 'groq', 'mistral', 'bedrock', 'vertexAI', 'openRouter']) {
      expect(targetField('llm', provider), provider).to.equal(null)
      expect(sendsToLocalAddress('llm', provider, PRIVATE), provider).to.equal(false)
    }
  })

  it('an unknown provider, or one named after an object property, has no target', () => {
    for (const provider of ['nope', '__proto__', 'constructor', 'toString', 'hasOwnProperty', '', null, 3]) {
      expect(targetField('llm', provider), String(provider)).to.equal(null)
      expect(sendsToLocalAddress('llm', provider, PRIVATE), String(provider)).to.equal(false)
    }
  })

  it('a self-hosted provider is local only at a private address', () => {
    expect(targetField('llm', 'openAICompatible')).to.equal('endpoint')
    expect(sendsToLocalAddress('llm', 'openAICompatible', PRIVATE)).to.equal(true)
    expect(sendsToLocalAddress('llm', 'openAICompatible', { endpoint: 'https://api.example.com/v1' })).to.equal(false)
    expect(sendsToLocalAddress('llm', 'ollama', {})).to.equal(false)
    expect(sendsToLocalAddress('llm', 'ollama', null)).to.equal(false)
  })

  it('reads the provider per model type: fireworks embeds at its endpoint but chats with its vendor', () => {
    expect(sendsToLocalAddress('embedding', 'fireworks', PRIVATE)).to.equal(true)
    expect(sendsToLocalAddress('llm', 'fireworks', PRIVATE)).to.equal(false)
  })

  it('entryIsLocal, the declaration check and the re-check all read the same table', () => {
    const claude = { modelKey: 'c', provider: 'anthropic', locality: 'local', configuration: PRIVATE } as never
    expect(entryIsLocal('llm', claude)).to.equal(false)
    expect(() => assertLocalityDeclarable('local', 'llm', 'anthropic', PRIVATE)).to.throw()
    const stored: Record<string, unknown> = { provider: 'anthropic', locality: 'local', configuration: PRIVATE }
    expect(revalidateLocality('llm', stored)).to.equal(true)
    expect(stored.locality).to.equal(undefined)
    const ollama = { modelKey: 'o', provider: 'ollama', locality: 'local', configuration: PRIVATE } as never
    expect(entryIsLocal('llm', ollama)).to.equal(true)
    expect(() => assertLocalityDeclarable('local', 'llm', 'ollama', PRIVATE)).to.not.throw()
  })

  describe('the entry cases Python also answers (contracts/ai-mode/locality-cases.json)', () => {
    let savedServer: string | undefined
    beforeEach(() => {
      savedServer = process.env.EMBEDDING_SERVER_URL
    })
    afterEach(() => {
      if (savedServer === undefined) delete process.env.EMBEDDING_SERVER_URL
      else process.env.EMBEDDING_SERVER_URL = savedServer
    })
    for (const c of ENTRY_CASES) {
      it(`${c.modelType}/${c.provider}: ${c.why}`, () => {
        if (c.embeddingServer === undefined) delete process.env.EMBEDDING_SERVER_URL
        else process.env.EMBEDDING_SERVER_URL = c.embeddingServer
        const entry = { modelKey: 'k', provider: c.provider, configuration: c.configuration, locality: c.locality } as never
        expect(entryIsLocal(c.modelType, entry)).to.equal(c.local)
      })
    }
  })

  describe('models PipesHub runs itself ("self")', () => {
    const SELF_ROWS: Array<[string, string]> = [['embedding', 'default'], ['embedding', 'huggingFace'], ['embedding', 'sentenceTransformers'], ['stt', 'whisper']]
    const entry = (provider: string, extra: Record<string, unknown> = {}) => ({ modelKey: 'k', provider, configuration: { model: 'm' }, ...extra }) as never
    let savedServer: string | undefined
    beforeEach(() => {
      savedServer = process.env.EMBEDDING_SERVER_URL
      delete process.env.EMBEDDING_SERVER_URL
    })
    afterEach(() => {
      if (savedServer === undefined) delete process.env.EMBEDDING_SERVER_URL
      else process.env.EMBEDDING_SERVER_URL = savedServer
    })

    it('are local with no mark and no endpoint', () => {
      for (const [type, provider] of SELF_ROWS) {
        expect(targetField(type, provider), provider).to.equal('self')
        expect(entryIsLocal(type, entry(provider)), provider).to.equal(true)
        expect(runsInsidePipesHub(type, provider, {}), provider).to.equal(true)
        expect(runsInsidePipesHub(type, provider, null), provider).to.equal(true)
        expect(runsInsidePipesHub(type, provider, { endpoint: '' }), provider).to.equal(true)
        expect(() => assertLocalityDeclarable('local', type, provider, {}), provider).to.not.throw()
      }
    })

    it('are judged by their server whatever their endpoint says: their clients never read it', () => {
      for (const [type, provider] of SELF_ROWS) {
        const remote = { model: 'm', endpoint: 'https://models.example.com/v1' }
        expect(entryIsLocal(type, entry(provider, { configuration: remote })), provider).to.equal(true)
        expect(() => assertLocalityDeclarable('local', type, provider, remote), provider).to.not.throw()
      }
      process.env.EMBEDDING_SERVER_URL = 'https://embeddings.example.com'
      for (const [type, provider] of SELF_ROWS) {
        const expected = type === 'stt' // whisper runs in process
        expect(entryIsLocal(type, entry(provider, { configuration: PRIVATE, locality: 'local' })), provider).to.equal(expected)
        expect(sendsToLocalAddress(type, provider, PRIVATE), provider).to.equal(expected)
      }
    })

    it('the embedders stop being local when the deployment points the embedding server at a public address', () => {
      process.env.EMBEDDING_SERVER_URL = 'https://embeddings.example.com'
      for (const provider of ['default', 'huggingFace', 'sentenceTransformers']) expect(entryIsLocal('embedding', entry(provider)), provider).to.equal(false)
      expect(entryIsLocal('stt', entry('whisper')), 'whisper runs in process').to.equal(true)
      process.env.EMBEDDING_SERVER_URL = 'http://embedding-server:8002'
      expect(entryIsLocal('embedding', entry('default'))).to.equal(true)
    })

    it('is a row of its builder only: the same provider names under another model type are not self', () => {
      expect(targetField('llm', 'whisper')).to.equal(null)
      expect(targetField('llm', 'default')).to.equal(null)
      expect(entryIsLocal('llm', entry('default'))).to.equal(false)
      expect(targetField('stt', 'default')).to.equal(null)
    })
  })
})
