import { expect } from 'chai'
import { readFileSync } from 'fs'
import { join } from 'path'
import yaml from 'js-yaml'
import { OAuthScopeNames } from '../../../src/libs/enums/oauth-scopes.enum'
import { AI_MODES } from '../../../src/modules/ai_mode/contract'
import { AI_MODE_ERROR_CODES } from '../../../src/modules/ai_mode/ai-mode.controller'
import { CARD_REASONS } from '../../../src/modules/ai_mode/preview'
import { MemoryKvStore, configRouter, withSecretKey } from './support/ai-mode-http'
import { schemaErrors } from './support/spec-schemas'

// The AI mode routes the gateway serves are the ones the published spec documents, with the same security, and the
// codes, modes and reasons the code sends are the ones the spec names.

const SPEC = join(__dirname, '..', '..', '..', 'src', 'modules', 'api-docs', 'pipeshub-openapi.yaml')
type Operation = { security?: unknown[]; responses?: Record<string, { description?: string }> }
type Spec = { paths: Record<string, Record<string, Operation>>; components: { schemas: Record<string, any> } }

describe('AI mode routes match the spec', () => {
  withSecretKey()
  const spec = yaml.load(readFileSync(SPEC, 'utf8')) as Spec
  const isAiModePath = (path: string) => path === '/ai-mode' || path.startsWith('/ai-mode/')

  const served = (): string[] =>
    (configRouter(new MemoryKvStore(), 'http://127.0.0.1:1').router as any).stack
      .filter((layer: any) => layer.route && isAiModePath(String(layer.route.path)))
      .flatMap((layer: any) => Object.keys(layer.route.methods).map((m) => `${m} /configurationManager${layer.route.path}`))
      .sort()
  const documented = (): string[] =>
    Object.entries(spec.paths)
      .filter(([path]) => isAiModePath(path.replace(/^\/configurationManager/, '')) && path.startsWith('/configurationManager/'))
      .flatMap(([path, ops]) => Object.keys(ops).map((m) => `${m} ${path}`))
      .sort()

  it('documents exactly the routes the gateway serves', () => {
    expect(served()).to.deep.equal(['get /configurationManager/ai-mode', 'post /configurationManager/ai-mode/preview', 'put /configurationManager/ai-mode'])
    expect(documented()).to.deep.equal(served())
  })

  it('lists config:read on the read, and no OAuth scope on the session-only writes', () => {
    expect(spec.paths['/configurationManager/ai-mode']!.get!.security).to.deep.equal([{ bearerAuth: [] }, { oauth2: [OAuthScopeNames.CONFIG_READ] }])
    expect(spec.paths['/configurationManager/ai-mode']!.put!.security).to.deep.equal([{ bearerAuth: [] }])
    expect(spec.paths['/configurationManager/ai-mode/preview']!.post!.security).to.deep.equal([{ bearerAuth: [] }])
  })

  it('names every mode, and the card reasons and error codes the code sends', () => {
    expect(spec.components.schemas.AiModeName.enum).to.deep.equal([...AI_MODES])
    const reasons = spec.components.schemas.AiModeCard.properties.reasons.description as string
    for (const reason of Object.values(CARD_REASONS)) expect(reasons, reason).to.contain(reason)
    const put = spec.paths['/configurationManager/ai-mode']!.put!
    const documentedText = JSON.stringify(put.responses) + JSON.stringify(spec.components.schemas.AiModeJobEvent)
    for (const code of Object.values(AI_MODE_ERROR_CODES)) expect(documentedText, code).to.contain(code)
  })

  it('marks the stored mode read-only on the AI models settings, and locality on each model entry', () => {
    expect(spec.components.schemas.StoredAiModeSetting.readOnly).to.equal(true)
    for (const name of ['AIModelsConfig', 'StoredAIModelsConfig']) {
      expect(spec.components.schemas[name].properties.aiMode, name).to.deep.equal({ $ref: '#/components/schemas/StoredAiModeSetting' })
    }
    for (const name of ['AIModelProviderConfig', 'AddAIModelProviderRequest']) {
      expect(spec.components.schemas[name].properties.locality.enum, name).to.deep.equal(['local'])
    }
  })

  it('lets an update remove the local mark with null, and nothing else', () => {
    const locality = 'UpdateAIModelProviderRequest/properties/locality'
    expect(schemaErrors(locality, 'local')).to.equal(null)
    expect(schemaErrors(locality, null)).to.equal(null)
    expect(schemaErrors(locality, 'remote')).to.not.equal(null)
    expect(schemaErrors('AddAIModelProviderRequest/properties/locality', null)).to.not.equal(null)
  })
})
