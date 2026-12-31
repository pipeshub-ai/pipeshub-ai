import 'reflect-metadata'
import { expect } from 'chai'
import { readFileSync } from 'fs'
import { join } from 'path'
import yaml from 'js-yaml'

import { RATE_LIMIT_MAX } from '../../src/modules/configuration_manager/validator/validators'

// The published shape of `configuration.rateLimit` is the one the validator enforces.

const SPEC = join(__dirname, '..', '..', 'src', 'modules', 'api-docs', 'pipeshub-openapi.yaml')
type Schema = Record<string, any>
const spec = yaml.load(readFileSync(SPEC, 'utf8')) as { components: { schemas: Record<string, Schema> }; paths: Record<string, any> }

describe('openapi: AIModelRateLimit', () => {
  const limit = spec.components.schemas.AIModelRateLimit as Schema

  it('is a closed object marked beta', () => {
    expect(limit.type).to.equal('object')
    expect(limit.additionalProperties).to.equal(false)
    expect(limit['x-pipeshub-stability']).to.equal('beta')
    // OpenAPI 3.0 keeps the referenced schema's own constraints, so a null needs the schema itself to allow it.
    expect(limit.nullable, 'null is accepted through the reference').to.equal(true)
  })

  it('has exactly the two per-minute keys, whole numbers from 1 to the validator maximum, nullable', () => {
    expect(Object.keys(limit.properties)).to.have.members(['requestsPerMinute', 'tokensPerMinute'])
    for (const key of ['requestsPerMinute', 'tokensPerMinute']) {
      const property = limit.properties[key]
      expect(property, key).to.include({ type: 'integer', minimum: 1, maximum: RATE_LIMIT_MAX, nullable: true })
    }
    expect(limit.required).to.equal(undefined)
  })

  it('is referenced from the provider configuration as a nullable property', () => {
    const configuration = spec.components.schemas.AIModelProviderConfiguration as Schema
    expect(configuration.additionalProperties).to.equal(false)
    const property = configuration.properties.rateLimit
    expect(property.nullable).to.equal(true)
    expect(property.type, 'a nullable property declares its type').to.equal('object')
    expect(property.allOf).to.deep.equal([{ $ref: '#/components/schemas/AIModelRateLimit' }])
  })

  it("is on the batch route's per-model configuration", () => {
    const body = spec.paths['/configurationManager/ai-models/providers/batch'].post.requestBody.content['application/json'].schema
    const perModel = body.properties.models.items.properties.configuration.properties.rateLimit
    expect(perModel.allOf).to.deep.equal([{ $ref: '#/components/schemas/AIModelRateLimit' }])
  })

  it('is named in the list of keys a read returns', () => {
    const text = readFileSync(SPEC, 'utf8')
    expect(text).to.include('`dimensions`, `defaultReasoningEffort`, `customReasoningEffort`, `rateLimit`')
    expect(text).to.not.match(/`dimensions`, `defaultReasoningEffort`, and/)
  })
})
