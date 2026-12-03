import 'reflect-metadata'
import { expect } from 'chai'
import { generateKeyPairSync, KeyObject } from 'crypto'
import jwt from 'jsonwebtoken'
import {
  CLIENT_ASSERTION_TYPE,
  clientIdOfAssertion,
  resetClientAssertionState,
  verifyClientAssertion,
} from '../../../../src/modules/oauth_provider/services/client_assertion'
import {
  ClientMetadataDocument,
  fetchClientMetadataDocument,
  setClientMetadataGetter,
} from '../../../../src/modules/oauth_provider/services/client_metadata_document'
import { InvalidClientError } from '../../../../src/libs/errors/oauth.errors'

// Shaped like ChatGPT's document (chatgpt.com/oauth/<id>/client.json).
const ID = 'https://chatgpt.example.com/oauth/app/client.json'
const JWKS_URI = 'https://chatgpt.example.com/oauth/jwks.json'
const TOKEN_ENDPOINT = 'https://pipeshub.example.com/api/v1/oauth2/token'
const ISSUER = 'https://pipeshub.example.com'
const AUDIENCES: [string, ...string[]] = [TOKEN_ENDPOINT, ISSUER]

const { privateKey, publicKey } = generateKeyPairSync('rsa', { modulusLength: 2048 })
const other = generateKeyPairSync('rsa', { modulusLength: 2048 })
const jwkOf = (key: KeyObject, kid: string) => ({ ...key.export({ format: 'jwk' }), kid, use: 'sig', alg: 'RS256' })

const document = {
  client_id: ID,
  client_name: 'ChatGPT',
  redirect_uris: ['https://chatgpt.example.com/connector/oauth/cb'],
  grant_types: ['authorization_code', 'refresh_token'],
  token_endpoint_auth_method: 'private_key_jwt',
  token_endpoint_auth_methods_supported: ['none', 'private_key_jwt'],
  token_endpoint_auth_signing_alg: 'RS256',
  jwks_uri: JWKS_URI,
}

let jwksFetches = 0
let served: Record<string, unknown> = {}
function serve(docOverrides: Record<string, unknown> = {}, keys: unknown[] = [jwkOf(publicKey, 'k1')]) {
  served = { [ID]: { ...document, ...docOverrides }, [JWKS_URI]: { keys } }
  setClientMetadataGetter(async (url) => {
    if (url.href === JWKS_URI) jwksFetches++
    const body = served[url.href]
    if (body === undefined) throw new Error('HTTP 404')
    return JSON.stringify(body)
  })
}

let n = 0
function sign(claims: Record<string, unknown> = {}, opts: { key?: KeyObject; kid?: string; alg?: jwt.Algorithm } = {}): string {
  const now = Math.floor(Date.now() / 1000)
  return jwt.sign(
    { iss: ID, sub: ID, aud: TOKEN_ENDPOINT, iat: now, exp: now + 300, jti: `jti-${++n}`, ...claims },
    opts.key ?? privateKey,
    { algorithm: opts.alg ?? 'RS256', keyid: opts.kid ?? 'k1' },
  )
}
const request = (assertion: unknown) => ({ client_assertion_type: CLIENT_ASSERTION_TYPE, client_assertion: assertion })

async function rejection(p: Promise<unknown>): Promise<Error> {
  try {
    await p
  } catch (e) {
    return e as Error
  }
  throw new Error('expected a rejection')
}

describe('client_assertion (private_key_jwt for metadata document clients)', () => {
  let doc: ClientMetadataDocument
  beforeEach(async () => {
    resetClientAssertionState()
    jwksFetches = 0
    serve()
    doc = await fetchClientMetadataDocument(ID)
  })
  afterEach(() => setClientMetadataGetter())

  it('reads a private_key_jwt document like ChatGPT\'s', () => {
    expect(doc.token_endpoint_auth_method).to.equal('private_key_jwt')
    expect(doc.jwks_uri).to.equal(JWKS_URI)
    expect(doc.token_endpoint_auth_signing_alg).to.equal('RS256')
  })

  it('accepts an assertion signed with the published key, for the token endpoint or the issuer', async () => {
    await verifyClientAssertion(doc, request(sign()), AUDIENCES)
    await verifyClientAssertion(doc, request(sign({ aud: ISSUER })), AUDIENCES)
    await verifyClientAssertion(doc, request(sign({ aud: [TOKEN_ENDPOINT, 'https://other.example.com'] })), AUDIENCES)
    expect(jwksFetches).to.equal(1)
  })

  it('accepts keys given inline in the document', async () => {
    serve({ jwks_uri: undefined, jwks: { keys: [jwkOf(publicKey, 'k1')] } })
    const inline = await fetchClientMetadataDocument(ID)
    await verifyClientAssertion(inline, request(sign()), AUDIENCES)
    expect(jwksFetches).to.equal(0)
  })

  it('refuses assertions that are not the client\'s own, current and single-use', async () => {
    const now = Math.floor(Date.now() / 1000)
    const cases: Array<[unknown, string]> = [
      [sign({}, { key: other.privateKey }), 'invalid signature'],
      [sign({ aud: 'https://evil.example.com/token' }), 'audience'],
      [sign({ iss: 'https://evil.example.com/c.json' }), 'issuer'],
      [sign({ sub: 'https://evil.example.com/c.json' }), 'subject'],
      [sign({ iat: now - 900, exp: now - 600 }), 'expired'],
      [sign({ exp: now + 7200 }), 'lives too long'],
      [sign({ jti: undefined }), 'must have a jti'],
      [sign({}, { kid: 'unknown' }), 'no key "unknown"'],
      [sign({}, { alg: 'RS512' }), 'may not use'],
      [jwt.sign({ iss: ID, sub: ID, aud: TOKEN_ENDPOINT, jti: 'x' }, 'shared-secret', { algorithm: 'HS256', expiresIn: 60 }), 'may not use'],
      ['not-a-jwt', 'not a JWT'],
      [undefined, 'client_assertion is required'],
    ]
    for (const [assertion, msg] of cases) {
      const err = await rejection(verifyClientAssertion(doc, request(assertion), AUDIENCES))
      expect(err, msg).to.be.instanceOf(InvalidClientError)
      expect(err.message, msg).to.include(msg)
    }
  })

  it('refuses a replayed assertion', async () => {
    const assertion = sign()
    await verifyClientAssertion(doc, request(assertion), AUDIENCES)
    const err = await rejection(verifyClientAssertion(doc, request(assertion), AUDIENCES))
    expect(err.message).to.include('already been used')
  })

  it('refuses a request without the jwt-bearer assertion type', async () => {
    const err = await rejection(verifyClientAssertion(doc, { client_assertion: sign() }, AUDIENCES))
    expect(err.message).to.include('client_assertion_type')
  })

  it('refetches the key set once when the client rotates to a new key', async () => {
    await verifyClientAssertion(doc, request(sign()), AUDIENCES)
    served[JWKS_URI] = { keys: [jwkOf(other.publicKey, 'k2')] }
    const later = Date.now() + 60_000
    const now = Math.floor(later / 1000)
    await verifyClientAssertion(doc, request(sign({ iat: now, exp: now + 300 }, { key: other.privateKey, kid: 'k2' })), AUDIENCES, later)
    expect(jwksFetches).to.equal(2)
  })

  it('refuses a key set that publishes a private key', async () => {
    serve({}, [{ ...privateKey.export({ format: 'jwk' }), kid: 'k1' }])
    const err = await rejection(verifyClientAssertion(doc, request(sign()), AUDIENCES))
    expect(err.message).to.include('private key')
  })

  it('reads the client id from an assertion without trusting it', () => {
    expect(clientIdOfAssertion(sign())).to.equal(ID)
    expect(clientIdOfAssertion('junk')).to.equal(undefined)
    expect(clientIdOfAssertion(42)).to.equal(undefined)
  })

  it('rejects private_key_jwt documents without usable keys', async () => {
    const cases: Array<[Record<string, unknown>, string]> = [
      [{ jwks_uri: undefined }, 'exactly one of jwks_uri and jwks'],
      [{ jwks: { keys: [jwkOf(publicKey, 'k1')] } }, 'exactly one of jwks_uri and jwks'],
      [{ jwks_uri: 'http://chatgpt.example.com/jwks.json' }, 'jwks_uri must be'],
      [{ jwks_uri: undefined, jwks: { keys: [] } }, 'JSON Web Key Set'],
      [{ token_endpoint_auth_signing_alg: 'HS256' }, 'not supported'],
      [{ token_endpoint_auth_method: 'client_secret_basic' }, 'not supported'],
    ]
    for (const [overrides, msg] of cases) {
      serve(overrides)
      const err = await rejection(fetchClientMetadataDocument(ID))
      expect(err, msg).to.be.instanceOf(InvalidClientError)
      expect(err.message, msg).to.include(msg)
    }
  })
})
