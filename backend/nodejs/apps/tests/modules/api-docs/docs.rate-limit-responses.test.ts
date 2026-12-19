import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import express from 'express'
import { readFileSync } from 'fs'
import { join } from 'path'
import { AddressInfo } from 'net'
import yaml from 'js-yaml'
import {
  createGlobalRateLimiter,
  createKeyedRateLimiter,
} from '../../../src/libs/middlewares/rate-limit.middleware'
import { answerOAuthRateLimited } from '../../../src/modules/oauth_provider/utils/oauth-failure'
import { Logger } from '../../../src/libs/services/logger.service'

type Node = Record<string, any>

const SPEC = join(__dirname, '..', '..', '..', 'src', 'modules', 'api-docs', 'pipeshub-openapi.yaml')
const spec = yaml.load(readFileSync(SPEC, 'utf8')) as Node
const METHODS = ['get', 'post', 'put', 'patch', 'delete']

const resolve = (node: Node): Node => {
  let n = node
  while (typeof n?.$ref === 'string') {
    n = (n.$ref as string).replace('#/', '').split('/').reduce((acc: Node, k) => acc?.[k], spec)
  }
  return n
}

const documented429s = (): Array<[string, Node]> =>
  Object.entries(spec.paths as Node).flatMap(([path, item]) =>
    METHODS.filter((m) => (item as Node)[m]?.responses?.['429']).map(
      (m): [string, Node] => [`${m.toUpperCase()} ${path}`, resolve((item as Node)[m].responses['429'])],
    ),
  )

const IS_TYPE: Record<string, (v: unknown) => boolean> = {
  object: (v) => typeof v === 'object' && v !== null && !Array.isArray(v),
  array: Array.isArray,
  string: (v) => typeof v === 'string',
  integer: Number.isInteger,
  number: (v) => typeof v === 'number',
  boolean: (v) => typeof v === 'boolean',
}

/** Whether `schema` accepts `value`, for the keywords the error schemas use ($ref, anyOf, oneOf, type, nullable, properties, required, additionalProperties). */
const accepts =(schema: Node | undefined, value: unknown): boolean => {
  const s = schema && resolve(schema)
  if (!s) return true
  if (s.anyOf) return s.anyOf.some((branch: Node) => accepts(branch, value))
  if (s.oneOf) return s.oneOf.filter((branch: Node) => accepts(branch, value)).length === 1
  if (value === null && s.nullable) return true
  if (s.type && !IS_TYPE[s.type]?.(value)) return false
  if (s.type !== 'object' && !s.properties) return true
  if (!IS_TYPE.object(value)) return false
  const v = value as Node
  if ((s.required ?? []).some((k: string) => !(k in v))) return false
  return Object.entries(v).every(([k, val]) =>
    s.properties?.[k] ? accepts(s.properties[k], val) : s.additionalProperties !== false,
  )
}

/**
 * 429s the limiters never answer: internal routes the app-wide limiter skips (a verified service call) and
 * that have no limiter of their own, so only the route's thrown refusal (`ErrorResponse`) reaches the caller.
 */
const NO_LIMITER_429 = ['POST /agent-harness/internal/runs/{runId}/memories']

/** The OAuth endpoints whose limiter answers in the RFC 6749 shape (OAUTH_RFC_ENDPOINTS in oauth.provider.routes.ts). */
const OAUTH_RFC_429 = ['/token', '/revoke', '/introspect', '/register', '/device_authorization'].map((p) => `POST /oauth2${p}`)

const logger = { warn: sinon.stub(), debug: sinon.stub(), info: sinon.stub(), error: sinon.stub() } as unknown as Logger

/** The second request through a limiter that admits one: the real 429, over a real socket. */
async function limited(limiter: express.RequestHandler): Promise<{ status: number; retryAfter: string | null; body: Node }> {
  const app = express()
  app.use(limiter)
  app.get('/x', (_req, res) => { res.status(200).json({ ok: true }) })
  const server = app.listen(0, '127.0.0.1')
  await new Promise((done) => server.once('listening', done))
  try {
    const url = `http://127.0.0.1:${(server.address() as AddressInfo).port}/x`
    expect((await fetch(url)).status).to.equal(200)
    const res = await fetch(url)
    return { status: res.status, retryAfter: res.headers.get('retry-after'), body: (await res.json()) as Node }
  } finally {
    server.close()
  }
}

describe('The OpenAPI file documents the rate limiters\' 429 as they send it', () => {
  const body = resolve(spec.components.schemas.RateLimitErrorResponse)
  const errorSchema = body.properties.error

  for (const [name, limiter] of [
    ['the app-wide limiter', () => createGlobalRateLimiter(logger, 1)],
    ['a route\'s keyed limiter', () => createKeyedRateLimiter(logger, { prefix: `docs-${Math.random()}`, maxRequestsPerMinute: 1, message: 'Slow down' })],
  ] as const) {
    it(`RateLimited describes ${name}: same fields, the code its example names, a Retry-After header`, async () => {
      const sent = await limited(limiter())
      expect(sent.status).to.equal(429)
      expect(Object.keys(sent.body)).to.deep.equal(['error'])
      expect(Object.keys(sent.body.error).sort()).to.deep.equal(Object.keys(errorSchema.properties).sort())
      for (const field of errorSchema.required) expect(sent.body.error).to.have.property(field)
      expect(sent.body.error.code).to.equal(errorSchema.properties.code.example)
      expect(sent.body.error.retryAfter).to.equal(Number(sent.retryAfter))

      const shared = spec.components.responses.RateLimited
      expect(shared.content['application/json'].schema.$ref).to.equal('#/components/schemas/RateLimitErrorResponse')
      expect(resolve(shared.headers['Retry-After']).schema.type).to.equal('integer')
    })
  }

  it('RateLimitErrorResponse requires the two fields every limiter sends', () => {
    expect(errorSchema.required).to.have.members(['code', 'message'])
  })

  it('every documented 429 a limiter can answer accepts the body that route\'s limiter sends', async () => {
    const rest = (await limited(createGlobalRateLimiter(logger, 1))).body
    // The respond hook the OAuth router gives its limiter on the RFC endpoints; a fresh bucket keeps the count to this test.
    const rfc = (await limited(createKeyedRateLimiter(logger, {
      prefix: `docs-${Math.random()}`, maxRequestsPerMinute: 1, message: 'Slow down', respond: answerOAuthRateLimited,
    }))).body
    expect(rfc).to.deep.equal({ error: 'temporarily_unavailable', error_description: 'Slow down' })
    expect(documented429s().map(([op]) => op)).to.include.members(OAUTH_RFC_429)

    const refused = documented429s()
      .filter(([op, r]) => !accepts(r.content?.['application/json']?.schema, OAUTH_RFC_429.includes(op) ? rfc : rest))
      .map(([op]) => op)
    expect(refused, refused.join('\n')).to.deep.equal(NO_LIMITER_429)
  })

  it('the schema check refuses a wrong primitive type and a body two oneOf branches match', () => {
    const limiterBody = { error: { code: 'HTTP_TOO_MANY_REQUESTS', message: 'Slow down', retryAfter: 60 } }
    const errorObject = { type: 'object', properties: { code: { type: 'string' }, message: { type: 'string' } } }
    const wrapped = { type: 'object', properties: { error: errorObject } }
    expect(accepts({ type: 'string' }, limiterBody)).to.equal(false)
    expect(accepts({ type: 'object', properties: { error: { type: 'string' } } }, limiterBody)).to.equal(false)
    expect(accepts({ oneOf: [wrapped, { type: 'object' }] }, limiterBody)).to.equal(false)
    expect(accepts({ oneOf: [wrapped, { type: 'string' }] }, limiterBody)).to.equal(true)
    expect(accepts({ anyOf: [wrapped, { type: 'object' }] }, limiterBody)).to.equal(true)
    expect(accepts({ type: 'object', properties: { error: { type: 'object', nullable: true } } }, { error: null })).to.equal(true)
    expect(accepts(spec.components.schemas.RateLimitErrorResponse, limiterBody)).to.equal(true)
  })

  it('every documented 429 says which body it has', () => {
    const bare = documented429s().filter(([, r]) => !r.content?.['application/json']?.schema).map(([op]) => op)
    expect(bare, bare.join('\n')).to.deep.equal([])
  })

  it('every schema with a retryAfter beside a code names the code the limiters send', () => {
    const wrong: string[] = []
    const walk = (n: unknown, at: string): void => {
      if (!n || typeof n !== 'object') return
      const o = n as Node
      if (o.properties?.retryAfter && o.properties?.code && o.properties.code.example !== 'HTTP_TOO_MANY_REQUESTS') {
        wrong.push(`${at}: ${String(o.properties.code.example)}`)
      }
      for (const [k, v] of Object.entries(o)) walk(v, `${at}.${k}`)
    }
    walk(spec.components.schemas, 'schemas')
    expect(wrong, wrong.join('\n')).to.deep.equal([])
  })
})

describe('The rate-limit wording matches what the app-wide limiter does', () => {
  // Folded YAML: one line each, whatever the file's wrapping.
  const intro = String(spec.info.description).replace(/\s+/g, ' ')
  const rateLimits = intro.slice(intro.indexOf('**Rate limits.**'))
  const rateLimited = String(spec.components.responses.RateLimited.description).replace(/\s+/g, ' ')

  it('names the credential that selects the per-user bucket: a bearer session JWT this app signed', () => {
    for (const text of [rateLimits, rateLimited]) {
      expect(text).to.include('bearer session JWT this app signed')
      expect(text).not.to.include('valid session token')
    }
    expect(rateLimits).to.include('an OAuth access token or an `x-session-token` header does not select it')
  })

  it('names every route prefix counted per address, and RateLimited says so too', () => {
    for (const prefix of ['userAccount', 'auth', 'oauth2', 'orgAuthConfig', 'saml']) {
      expect(rateLimits).to.include(`\`/api/v1/${prefix}\``)
    }
    expect(rateLimited).to.include('sign-in, password and OAuth token routes the introduction lists are always counted per address')
  })

  it('only the five OAuth RFC routes answer the flat OAuth body; the device consent routes share the count, not the body', () => {
    const oauthRateLimited = String(spec.components.responses.OAuthRateLimited.description).replace(/\s+/g, ' ')
    const rfc = ['token', 'revoke', 'introspect', 'register', 'device_authorization']
    const refOf = (path: string) => spec.paths[path].post.responses['429'].$ref
    for (const route of rfc) {
      expect(refOf(`/oauth2/${route}`)).to.equal('#/components/responses/OAuthRateLimited')
    }
    for (const route of ['device/verify', 'device/consent']) {
      expect(refOf(`/oauth2/${route}`)).to.equal('#/components/responses/RateLimited')
    }
    const flat = rateLimits.slice(rateLimits.indexOf('except on the OAuth provider'))
    expect(flat.slice(0, flat.indexOf('describes'))).to.include('`/api/v1/oauth2/device_authorization`')
    expect(rateLimits).to.include('`/device/verify` and `/device/consent` share their count but answer the JSON body')
    expect(oauthRateLimited).to.include('`/device/verify` and `/device/consent` count here too but answer `RateLimited`')
  })

  it('a page load is refused by the bucket it is counted in, not only its address', () => {
    expect(rateLimits).to.include('the bucket it is counted in')
    expect(rateLimits).not.to.include('while its address is over the limit')
  })

  it('only the app-wide limiter answers a browser navigation with the HTML page; a route\'s limiter answers JSON', async () => {
    expect(rateLimits).to.include('the app-wide limiter\'s refusal of a browser navigation')
    expect(rateLimits).to.include('answers the same JSON body, to a browser navigation too')
    expect(rateLimits).to.include('which answer the flat OAuth error body `OAuthRateLimited` describes')

    const navigation = { accept: 'text/html,application/xhtml+xml,*/*;q=0.8' }
    const answer = async (limiter: express.RequestHandler): Promise<string | null> => {
      const app = express()
      app.use(limiter)
      app.get('/x', (_req, res) => { res.status(200).json({ ok: true }) })
      const server = app.listen(0, '127.0.0.1')
      await new Promise((done) => server.once('listening', done))
      try {
        const url = `http://127.0.0.1:${(server.address() as AddressInfo).port}/x`
        await fetch(url, { headers: navigation })
        const res = await fetch(url, { headers: navigation })
        expect(res.status).to.equal(429)
        return res.headers.get('content-type')
      } finally {
        server.close()
      }
    }
    expect(await answer(createGlobalRateLimiter(logger, 1))).to.match(/^text\/html/)
    expect(await answer(createKeyedRateLimiter(logger, {
      prefix: `docs-${Math.random()}`, maxRequestsPerMinute: 1, message: 'Slow down',
    }))).to.match(/^application\/json/)
  })
})
