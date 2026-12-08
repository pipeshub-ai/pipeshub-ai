import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { readFileSync } from 'fs'
import { join } from 'path'
import yaml from 'js-yaml'
import type { NextFunction, Request, Response } from 'express'
import { ErrorMiddleware } from '../../../src/libs/middlewares/error.middleware'
import { BadRequestError, UnauthorizedError } from '../../../src/libs/errors/http.errors'
import { DomainHttpError } from '../../../src/libs/errors/domain-http.error'

class TestDomainError extends DomainHttpError {
  constructor() {
    super('CONVERSATION_BUSY', 'Busy', 409, { activeRun: { userId: 'u1', startedAt: '2026-10-01T00:00:00.000Z' } })
  }
}

/**
 * What the middleware sends must be what the published spec promises.
 *
 * The error schema sets `additionalProperties: false`, so a field added to the
 * body without being added to the spec makes every response-validation test
 * fail at once - which is how `requestId` took out 127 of them, and only on the
 * nightly, hours after it merged. This checks the same thing on every run.
 */

const SPEC = join(
  __dirname, '..', '..', '..', 'src', 'modules', 'api-docs', 'pipeshub-openapi.yaml',
)

interface ErrorSchema {
  additionalProperties?: boolean
  required?: string[]
  properties?: Record<string, { type?: string }>
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null

/**
 * Every error payload in the spec, not just the shared one.
 *
 * Routes declare their own error envelopes inline as well as referencing
 * `ErrorResponse`, and each carries its own `additionalProperties: false`. A
 * check against the shared schema alone would pass while an inline one still
 * rejected the body.
 */
function errorPayloadSchemas(): Array<{ where: string; schema: ErrorSchema }> {
  const spec = yaml.load(readFileSync(SPEC, 'utf8'))
  const found: Array<{ where: string; schema: ErrorSchema }> = []

  const walk = (node: unknown, path: string): void => {
    if (Array.isArray(node)) {
      node.forEach((item, i) => walk(item, `${path}[${i}]`))
      return
    }
    if (!isRecord(node)) return

    const properties = node.properties
    if (
      node.additionalProperties === false &&
      isRecord(properties) &&
      'code' in properties &&
      'message' in properties &&
      // A body that says whether the call worked is a route's own result, not the
      // error envelope: the bulk restore reports each item's `success`, its HTTP
      // status as an integer `code`, and a `message`. No error envelope declares it.
      !('success' in properties) &&
      // One entry of `fieldErrors` (field, message, code) names the input a problem
      // belongs to; it sits inside the envelope and is not an envelope itself.
      !('field' in properties)
    ) {
      found.push({ where: path, schema: node as ErrorSchema })
    }
    for (const [key, value] of Object.entries(node)) walk(value, `${path}.${key}`)
  }

  walk(spec, '')
  return found
}

function bodyFromMiddleware(error: Error, requestId?: string): Record<string, unknown> {
  let body: { error: Record<string, unknown> } | undefined
  const res = {
    headersSent: false,
    status: () => res,
    json: (payload: { error: Record<string, unknown> }) => {
      body = payload
      return res
    },
    send: () => res,
    setHeader: () => res,
    getHeader: () => undefined,
  } as unknown as Response

  const req = {
    headers: {}, path: '/t', method: 'GET', query: {}, params: {},
    get: () => undefined,
    ...(requestId ? { context: { requestId } } : {}),
  } as unknown as Request

  const middleware = ErrorMiddleware as unknown as { logger: Record<string, sinon.SinonStub> }
  const original = middleware.logger
  middleware.logger = {
    error: sinon.stub(), warn: sinon.stub(), info: sinon.stub(), debug: sinon.stub(),
  }
  try {
    ErrorMiddleware.handleError()(
      error, req, res, sinon.stub() as unknown as NextFunction,
    )
  } finally {
    middleware.logger = original
  }
  if (!body) throw new Error('the middleware sent no JSON body')
  return body.error
}

describe('the error body matches the published spec', () => {
  afterEach(() => {
    sinon.restore()
  })

  it('sends no field any error schema in the spec forbids', () => {
    const schemas = errorPayloadSchemas()
    expect(schemas.length, 'the spec should still declare error payloads').to.be.greaterThan(0)

    const body = bodyFromMiddleware(new UnauthorizedError('No token provided'), 'req-123')
    const sent = Object.keys(body)

    const rejected = schemas.flatMap(({ where, schema }) =>
      sent
        .filter((key) => !Object.keys(schema.properties ?? {}).includes(key))
        .map((key) => `${where}: ${key}`),
    )

    expect(
      rejected,
      `add it to that schema in ${SPEC.split('src/')[1]} before shipping it`,
    ).to.deep.equal([])
  })

  it('declares the right type for every field it sends', () => {
    const body = bodyFromMiddleware(new UnauthorizedError('No token provided'), 'req-123')

    const wrong = errorPayloadSchemas().flatMap(({ where, schema }) =>
      Object.entries(body)
        .filter(([key, value]) => {
          const declared = schema.properties?.[key]?.type
          return declared !== undefined && declared !== typeof value
        })
        .map(([key, value]) => `${where}: ${key} is ${typeof value}`),
    )

    expect(wrong).to.deep.equal([])
  })

  it('sends everything every error schema requires', () => {
    const sent = Object.keys(bodyFromMiddleware(new UnauthorizedError('No token provided')))
    const missing = errorPayloadSchemas().flatMap(({ where, schema }) =>
      (schema.required ?? []).filter((key) => !sent.includes(key)).map((key) => `${where}: ${key}`),
    )
    expect(missing).to.deep.equal([])
  })

  it('still names the request when one was assigned', () => {
    const sent = bodyFromMiddleware(new UnauthorizedError('No token provided'), 'req-123')
    expect(sent.requestId).to.equal('req-123')
  })

  // H3 RL-9: the routes that relay a Python refusal answer with ErrorResponse.
  it('allows the reasonCode a relayed refusal carries, as a string, in ErrorResponse', () => {
    const shared = errorPayloadSchemas().find(({ where }) => where === '.components.schemas.ErrorResponse.properties.error')
    expect(shared, 'ErrorResponse.error').to.not.equal(undefined)
    const body = bodyFromMiddleware(new BadRequestError('not an image reference', { reasonCode: 'runner_spec_invalid' }))
    expect(body.reasonCode).to.equal('runner_spec_invalid')
    const declared = shared?.schema.properties ?? {}
    expect(Object.keys(body).filter((key) => !(key in declared))).to.deep.equal([])
    expect(declared.reasonCode?.type).to.equal('string')
  })

  it('accepts a domain error body (details, unprefixed code) in every error schema', () => {
    const body = bodyFromMiddleware(new TestDomainError(), 'req-9')
    expect(body).to.have.property('details')

    const schemas = errorPayloadSchemas()
    const rejected = schemas.flatMap(({ where, schema }) =>
      Object.entries(body)
        .filter(([key, value]) => {
          const declared = schema.properties?.[key]
          return declared === undefined || (declared.type !== undefined && declared.type !== typeof value)
        })
        .map(([key]) => `${where}: ${key}`),
    )
    expect(rejected).to.deep.equal([])
  })

  it('declares top-level searchIncomplete as a string on ErrorResponse', () => {
    const spec = yaml.load(readFileSync(SPEC, 'utf8')) as {
      components?: { schemas?: { ErrorResponse?: ErrorSchema } }
    }
    const envelope = spec.components?.schemas?.ErrorResponse
    expect(envelope?.properties?.searchIncomplete?.type).to.equal('string')
  })
})
