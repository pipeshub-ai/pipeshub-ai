import { expect } from 'chai'
import { readFileSync } from 'fs'
import { join } from 'path'
import yaml from 'js-yaml'
import Ajv from 'ajv'
import { CUT_SHORT_REASONS } from '../../src/modules/agent-harness/contracts/generated/core/enums'

// A client that validates against this spec drops a field the server sends but the schema lacks, fails the whole
// response on a field the schema requires but the server leaves out, and can type an error body only where the
// response declares one.

const SPEC = join(__dirname, '..', '..', 'src', 'modules', 'api-docs', 'pipeshub-openapi.yaml')
type Schema = Record<string, any>
const spec = yaml.load(readFileSync(SPEC, 'utf8')) as {
  paths: Record<string, Record<string, Schema>>
  components: { schemas: Record<string, any> }
}
const schemas = spec.components.schemas
const ERROR_RESPONSE = '#/components/schemas/ErrorResponse'

function operation(id: string): Schema {
  for (const ops of Object.values(spec.paths)) {
    for (const op of Object.values(ops)) {
      if (op && typeof op === 'object' && op.operationId === id) return op
    }
  }
  throw new Error(`no operation ${id}`)
}

const jsonSchema = (response: Schema | undefined): Schema | undefined => response?.content?.['application/json']?.schema

function conversationOfGet(): Schema {
  return jsonSchema(operation('getConversationById').responses['200'])!.properties.conversation
}

describe('openapi: connector filter shapes', () => {
  it('ConnectorFilterValue keeps a saved filter\'s key, as an optional string', () => {
    const value = schemas.ConnectorFilterValue
    expect(value.properties.key, 'without it a client validating against the schema drops the key the server stores').to.include({ type: 'string' })
    expect(value.required).to.not.include('key')
  })

  it('AppliedFilterNode requires only the id, as a scope stored from request ids holds nothing else', () => {
    expect(schemas.AppliedFilterNode.required).to.deep.equal(['id'])
  })

  it('a sync or indexing section of the filters must hold its values, so a client cannot send an empty one', () => {
    for (const section of ['sync', 'indexing']) {
      expect(schemas.ConnectorFiltersConfig.properties[section].required, section).to.deep.equal(['values'])
    }
  })
})

describe('openapi: error responses', () => {
  it('describes the error middleware\'s body with the one ErrorResponse schema', () => {
    expect(schemas).to.not.have.property('ApplicationJsonErrorResponse')
  })

  it('declares the body of a regenerate refused with 404 or 409', () => {
    const { responses } = operation('regenerateAnswer')
    for (const code of ['404', '409']) {
      expect(jsonSchema(responses[code])?.$ref, code).to.equal(ERROR_RESPONSE)
    }
  })

  it('declares a body for every error of a published operation', () => {
    const bodiless: string[] = []
    for (const ops of Object.values(spec.paths)) {
      for (const op of Object.values(ops)) {
        if (!op || typeof op !== 'object' || op['x-pipeshub-sdk'] !== true) continue
        for (const [code, response] of Object.entries<Schema>(op.responses ?? {})) {
          if (!/^[45]/.test(code) || response.$ref || response.content) continue
          bodiless.push(`${op.operationId} ${code}`)
        }
      }
    }
    expect(bodiless).to.deep.equal([])
  })

  it('declares the reason a failed attachment delete carries, on both routes', () => {
    for (const name of ['deleteConversationChatAttachment', 'deleteAgentConversationChatAttachment']) {
      const responses = operation(name).responses
      for (const code of ['404', '409', '502', '503']) {
        expect(jsonSchema(responses[code])?.$ref, `${name} ${code}`).to.equal(ERROR_RESPONSE)
        expect(responses[code].description, `${name} ${code}`).to.not.match(/empty body/i)
      }
    }
  })

  it('declares the 404 of deleting an agent conversation that is gone', () => {
    expect(jsonSchema(operation('deleteAgentConversationById').responses['404'])?.$ref).to.equal(ERROR_RESPONSE)
  })

  it('names error_description as the message of the OAuth error bodies', () => {
    for (const name of ['OAuthErrorResponse', 'OAuthBearerTokenError']) {
      expect(schemas[name].properties.error_description['x-speakeasy-error-message'], name).to.equal(true)
    }
  })
})

describe('openapi: conversation fields', () => {
  it('lists the run a conversation is still answering', () => {
    for (const [name, conversation] of [
      ['getConversationById', conversationOfGet()],
      ['AgentConversationDetail', schemas.AgentConversationDetail],
    ] as const) {
      expect(conversation.properties.activeRunId, name).to.include({ type: 'string', nullable: true })
      expect(conversation.required ?? [], name).to.not.include('activeRunId')
    }
  })

  it('lists how the run that wrote an answer ended, requiring nothing of an older answer', () => {
    const messages: Array<[string, Schema]> = [
      ['getConversationById', conversationOfGet().properties.messages.items],
      ['Message', schemas.Message],
      ['AgentConversationDetailMessage', schemas.AgentConversationDetailMessage],
      ['MessagePart', schemas.MessagePart],
    ]
    for (const [name, message] of messages) {
      expect(message.properties.runOutcome, name).to.deep.equal({ $ref: '#/components/schemas/RunOutcome' })
    }
    expect(schemas.RunOutcome.required).to.equal(undefined)
  })

  it('lists the stored message fields on the conversation GET as Message does', () => {
    const items = conversationOfGet().properties.messages.items
    for (const key of ['runId', 'errorCode', 'truncatedBy', 'answerHidden', 'activityWithheld', 'foreignTurn',
      'answerMatchType', 'copied', 'senderId']) {
      expect(items.properties[key], key).to.deep.equal(schemas.Message.properties[key])
    }
  })

  it('lists every reason the server gives for a run cut short, wherever truncatedBy has an enum', () => {
    const found: string[][] = []
    const walk = (node: unknown): void => {
      if (Array.isArray(node)) return node.forEach(walk)
      if (!node || typeof node !== 'object') return
      for (const [key, value] of Object.entries(node as Schema)) {
        if (key === 'truncatedBy' && Array.isArray(value?.enum) && value.enum.includes('budget')) found.push(value.enum)
        walk(value)
      }
    }
    walk(spec)
    expect(found).to.have.length.greaterThan(0)
    for (const values of found) expect(values).to.deep.equal([...CUT_SHORT_REASONS])
  })
})

describe('openapi: search scope', () => {
  it('offers search to a token holding semantic:read, which the gateway and the search service both accept', () => {
    expect(operation('search').security).to.deep.include({ oauth2: ['semantic:read'] })
  })
})

describe('openapi: the caller\'s own role', () => {
  it('describes every field GET /users/me/role sends, so a validating client keeps them all', () => {
    const body = jsonSchema(operation('getMyRole').responses['200'])!
    expect(body.additionalProperties).to.equal(false)
    expect(Object.keys(body.properties).sort()).to.deep.equal(['kind', 'knowledgeLimit', 'role'])
    expect(body.required).to.deep.equal(['role', 'kind'])
    expect(body.properties.role.enum).to.deep.equal(['admin', 'member'])
    expect(body.properties.kind.enum).to.deep.equal(['person', 'service'])
    // A token's limit as stored now, null for none: OpenAPI 3.0 carries `nullable` into no allOf/$ref branch, so the
    // shape is written out (as UpdatePatKnowledgeLimitRequest does) and a validating client keeps the null.
    const limit = body.properties.knowledgeLimit
    expect(limit).to.include({ type: 'object', nullable: true })
    for (const key of ['$ref', 'allOf', 'oneOf', 'anyOf']) expect(limit, key).to.not.have.property(key)
    expect(limit.additionalProperties).to.equal(schemas.KnowledgeLimit.additionalProperties)
    expect(limit.properties).to.deep.equal(schemas.KnowledgeLimit.properties)
  })

  it('validates every body the route answers, a token with no limit included', () => {
    const validate = new Ajv({ nullable: true }).compile(jsonSchema(operation('getMyRole').responses['200'])!)
    const limit = { apps: ['3f1c0d2e-8a4b-4c6d-9e7f-0a1b2c3d4e5f'], recordGroups: [], records: [] }
    for (const body of [
      { role: 'admin', kind: 'person' },
      { role: 'member', kind: 'service' },
      { role: 'member', kind: 'person', knowledgeLimit: null },
      { role: 'member', kind: 'person', knowledgeLimit: limit },
    ]) {
      expect(validate(body), JSON.stringify(validate.errors)).to.equal(true)
    }
    expect(validate({ role: 'member' }), 'kind is always sent').to.equal(false)
  })
})
