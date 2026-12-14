import 'reflect-metadata'
import { expect } from 'chai'
import { generateKeyPairSync, KeyObject } from 'crypto'
import jwt from 'jsonwebtoken'
import sinon from 'sinon'
import {
  CLIENT_ASSERTION_TYPE,
  ClientAssertionReplayStoreError,
  clientIdOfAssertion,
  resetClientAssertionState,
  useClientAssertionReplayStore,
  verifyClientAssertion,
} from '../../../../src/modules/oauth_provider/services/client_assertion'
import { InProcessCacheService } from '../../../../src/libs/services/redis.service'
import type { ICacheService } from '../../../../src/libs/services/cache/cacheService.interface'
import {
  ClientMetadataDocument,
  ClientMetadataUnavailableError,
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
      // A future iat must not let the id be kept for a year, nor pass because exp - iat is negative.
      [sign({ iat: now + 365 * 86400, exp: now + 365 * 86400 + 300 }), 'issued in the future'],
      [sign({ iat: now + 365 * 86400, exp: now + 300 }), 'issued in the future'],
      [sign({ iat: now + 120 }), 'issued in the future'],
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

  it('accepts an assertion without iat (it is optional) and one with iat within the clock tolerance', async () => {
    const now = Math.floor(Date.now() / 1000)
    const noIat = jwt.sign({ iss: ID, sub: ID, aud: TOKEN_ENDPOINT, exp: now + 300, jti: 'no-iat' }, privateKey, { algorithm: 'RS256', keyid: 'k1', noTimestamp: true })
    expect(jwt.decode(noIat, { json: true })?.iat).to.equal(undefined)
    await verifyClientAssertion(doc, request(noIat), AUDIENCES)
    await verifyClientAssertion(doc, request(sign({ iat: now + 30 })), AUDIENCES)
  })

  it('refuses the same assertion sent twice at once, with no shared store', async () => {
    const assertion = sign()
    const results = await Promise.allSettled([
      verifyClientAssertion(doc, request(assertion), AUDIENCES),
      verifyClientAssertion(doc, request(assertion), AUDIENCES),
    ])
    expect(results.filter((r) => r.status === 'fulfilled')).to.have.length(1)
  })

  it('refuses, as invalid_client, an assertion whose payload is not JSON', async () => {
    const b64 = (v: string) => Buffer.from(v).toString('base64url')
    const junk = `${b64(JSON.stringify({ alg: 'RS256', kid: 'k1' }))}.${b64('not json')}.${b64('sig')}`
    expect(clientIdOfAssertion(junk)).to.equal(undefined)
    const err = await rejection(verifyClientAssertion(doc, request(junk), AUDIENCES))
    expect(err).to.be.instanceOf(InvalidClientError)
    expect(err.message).to.include('not a JWT')
  })

  it('fetches a rotated key set once for requests that arrive together', async () => {
    await verifyClientAssertion(doc, request(sign()), AUDIENCES)
    served[JWKS_URI] = { keys: [jwkOf(other.publicKey, 'k2')] }
    const later = Date.now() + 60_000
    const now = Math.floor(later / 1000)
    const fresh = () => sign({ iat: now, exp: now + 300 }, { key: other.privateKey, kid: 'k2' })
    await Promise.all([
      verifyClientAssertion(doc, request(fresh()), AUDIENCES, later),
      verifyClientAssertion(doc, request(fresh()), AUDIENCES, later),
    ])
    expect(jwksFetches).to.equal(2)
  })

  it('refuses a replayed assertion', async () => {
    const assertion = sign()
    await verifyClientAssertion(doc, request(assertion), AUDIENCES)
    const err = await rejection(verifyClientAssertion(doc, request(assertion), AUDIENCES))
    expect(err.message).to.include('already been used')
  })

  describe('the replay store shared by replicas', () => {
    // Another replica: its own process state, the same shared store.
    const onAnotherReplica = (store: ICacheService) => {
      resetClientAssertionState()
      useClientAssertionReplayStore(store)
    }

    it('refuses on one replica an assertion spent on another', async () => {
      const shared = new InProcessCacheService()
      useClientAssertionReplayStore(shared)
      const assertion = sign()
      await verifyClientAssertion(doc, request(assertion), AUDIENCES)
      onAnotherReplica(shared)
      const err = await rejection(verifyClientAssertion(doc, request(assertion), AUDIENCES))
      expect(err).to.be.instanceOf(InvalidClientError)
      expect(err.message).to.include('already been used')
      // A fresh assertion from the same client is still accepted there.
      await verifyClientAssertion(doc, request(sign()), AUDIENCES)
    })

    it('keeps the id as long as the assertion lives, plus the clock tolerance, in whole seconds', async () => {
      const clock = sinon.useFakeTimers({ now: Date.now(), toFake: ['Date'] })
      try {
        const shared = new InProcessCacheService()
        const setIfAbsent = sinon.spy(shared, 'setIfAbsent')
        useClientAssertionReplayStore(shared)
        const now = Math.floor(Date.now() / 1000)
        await verifyClientAssertion(doc, request(sign({ iat: now, exp: now + 300 })), AUDIENCES)
        const options = setIfAbsent.firstCall.args[2]
        expect(options?.namespace).to.equal('oauth:client-assertion')
        expect(options?.ttl).to.equal(360)
        // A fractional exp (NumericDate allows one) is rounded up, as Redis SET EX takes an integer.
        await verifyClientAssertion(doc, request(sign({ iat: now, exp: now + 300.5 })), AUDIENCES)
        expect(setIfAbsent.secondCall.args[2]?.ttl).to.equal(361)
      } finally {
        clock.restore()
      }
    })

    it('leaves the assertion usable after a store failure, so a retry with it can succeed', async () => {
      const flaky = new InProcessCacheService()
      const setIfAbsent = sinon.stub(flaky, 'setIfAbsent')
      setIfAbsent.onFirstCall().rejects(new Error('connection lost'))
      setIfAbsent.callThrough()
      useClientAssertionReplayStore(flaky)
      const assertion = sign()
      const err = await rejection(verifyClientAssertion(doc, request(assertion), AUDIENCES))
      expect(err).to.be.instanceOf(ClientAssertionReplayStoreError)
      await verifyClientAssertion(doc, request(assertion), AUDIENCES)
      const again = await rejection(verifyClientAssertion(doc, request(assertion), AUDIENCES))
      expect(again.message).to.include('already been used')
    })

    it('refuses an assertion that expired before the shared write, during verification', async () => {
      const clock = sinon.useFakeTimers({ now: Date.now(), toFake: ['Date'] })
      const realVerify = jwt.verify
      try {
        useClientAssertionReplayStore(new InProcessCacheService())
        // Time passes after the clock is read for the checks, before the store is written.
        sinon.stub(jwt, 'verify').callsFake(((...args: Parameters<typeof jwt.verify>) => {
          const result = (realVerify as (...a: unknown[]) => unknown)(...args)
          clock.tick(2_000)
          return result
        }) as typeof jwt.verify)
        const now = Math.floor(Date.now() / 1000)
        const err = await rejection(verifyClientAssertion(doc, request(sign({ iat: now - 120, exp: now - 59 })), AUDIENCES))
        expect(err).to.be.instanceOf(InvalidClientError)
        expect(err.message).to.include('expired')
      } finally {
        sinon.restore()
        clock.restore()
      }
    })

    it('refuses an assertion that expired while the store was answering', async () => {
      const clock = sinon.useFakeTimers({ now: Date.now(), toFake: ['Date'] })
      try {
        const slow = new InProcessCacheService()
        sinon.stub(slow, 'setIfAbsent').callsFake(async () => {
          clock.tick(2_000)
          return true
        })
        useClientAssertionReplayStore(slow)
        const now = Math.floor(Date.now() / 1000)
        // Valid until exp + 60 s, which falls during the two-second write.
        const err = await rejection(verifyClientAssertion(doc, request(sign({ iat: now - 120, exp: now - 59 })), AUDIENCES))
        expect(err).to.be.instanceOf(InvalidClientError)
        expect(err.message).to.include('expired')
      } finally {
        clock.restore()
      }
    })

    it('fails closed, as a store failure, when the store cannot answer', async () => {
      const broken = new InProcessCacheService()
      sinon.stub(broken, 'setIfAbsent').rejects(new Error('connection lost'))
      useClientAssertionReplayStore(broken)
      const err = await rejection(verifyClientAssertion(doc, request(sign()), AUDIENCES))
      expect(err).to.be.instanceOf(ClientAssertionReplayStoreError)
      expect(err).not.to.be.instanceOf(InvalidClientError)
    })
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

  it('refuses a public key that carries any private member, not only d', async () => {
    const { n, e, p, q, dp, dq, qi } = privateKey.export({ format: 'jwk' })
    for (const [name, member] of Object.entries({ p, q, dp, dq, qi, oth: [], k: 'c2VjcmV0' })) {
      resetClientAssertionState()
      serve({}, [{ kty: 'RSA', n, e, [name]: member, kid: 'k1', use: 'sig' }])
      const err = await rejection(verifyClientAssertion(doc, request(sign()), AUDIENCES))
      expect(err.message, name).to.include('private key')
    }
  })

  it('checks expiry at the time the key set arrived, not when the request came in', async () => {
    const clock = sinon.useFakeTimers({ now: Date.now(), toFake: ['Date'] })
    try {
      const now = Math.floor(Date.now() / 1000)
      const assertion = sign({ iat: now, exp: now + 30 })
      served[JWKS_URI] = { keys: [jwkOf(publicKey, 'k1')] }
      setClientMetadataGetter(async (url) => {
        // A slow jwks_uri: the assertion expires (past the clock tolerance) while it is fetched.
        clock.tick(120_000)
        return JSON.stringify(served[url.href])
      })
      const err = await rejection(verifyClientAssertion(doc, request(assertion), AUDIENCES))
      expect(err.message).to.include('expired')
    } finally {
      clock.restore()
    }
  })

  it('reads the client id from an assertion without trusting it', () => {
    expect(clientIdOfAssertion(sign())).to.equal(ID)
    expect(clientIdOfAssertion('junk')).to.equal(undefined)
    expect(clientIdOfAssertion(42)).to.equal(undefined)
  })

  describe('bounded caches', () => {
    // EC keys sign fast enough to fill a cache in a test.
    const ec = generateKeyPairSync('ec', { namedCurve: 'P-256' })
    const ecJwk = { ...ec.publicKey.export({ format: 'jwk' }), kid: 'e1', use: 'sig' }
    const ecDoc = (clientId: string, extra: Partial<ClientMetadataDocument> = {}): ClientMetadataDocument => ({
      client_id: clientId,
      redirect_uris: ['https://c.example.com/cb'],
      token_endpoint_auth_method: 'private_key_jwt',
      jwks: { keys: [ecJwk] },
      ...extra,
    })
    const ecSign = (clientId: string, jti: string) => {
      const now = Math.floor(Date.now() / 1000)
      return jwt.sign({ iss: clientId, sub: clientId, aud: TOKEN_ENDPOINT, iat: now, exp: now + 300, jti }, ec.privateKey, { algorithm: 'ES256', keyid: 'e1' })
    }

    it('gives each client its own share of the replay cache', async function () {
      this.timeout(30000)
      const greedy = ecDoc('https://greedy.example.com/c.json')
      let refused: Error | undefined
      for (let i = 0; i < 6000 && !refused; i++) {
        try {
          await verifyClientAssertion(greedy, request(ecSign(greedy.client_id, `g-${i}`)), AUDIENCES)
        } catch (e) {
          refused = e as Error
        }
      }
      expect(refused?.message).to.include('Too many client assertions')
      // Another client is not locked out by the first one's assertions.
      const polite = ecDoc('https://polite.example.com/c.json')
      await verifyClientAssertion(polite, request(ecSign(polite.client_id, 'p-1')), AUDIENCES)
    })

    it('forgets the least recently fetched key set past its limit', async function () {
      this.timeout(30000)
      setClientMetadataGetter(async (url) => {
        if (url.pathname.startsWith('/jwks-')) jwksFetches++
        return JSON.stringify({ keys: [ecJwk] })
      })
      const docFor = (i: number) => ecDoc('https://keys.example.com/c.json', { jwks: undefined, jwks_uri: `https://keys.example.com/jwks-${i}.json` })
      await verifyClientAssertion(docFor(0), request(ecSign('https://keys.example.com/c.json', 'k-0')), AUDIENCES)
      await verifyClientAssertion(docFor(0), request(ecSign('https://keys.example.com/c.json', 'k-0b')), AUDIENCES)
      expect(jwksFetches).to.equal(1)
      for (let i = 1; i <= 500; i++) {
        await verifyClientAssertion(docFor(i), request(ecSign('https://keys.example.com/c.json', `k-${i}`)), AUDIENCES)
      }
      expect(jwksFetches).to.equal(501)
      // The first one was pushed out, so it is fetched again.
      await verifyClientAssertion(docFor(0), request(ecSign('https://keys.example.com/c.json', 'k-0c')), AUDIENCES)
      expect(jwksFetches).to.equal(502)
    })
  })

  it('tells a host that cannot answer now from a client it refuses', async () => {
    const unavailable: Error[] = [
      Object.assign(new Error('connect ECONNREFUSED'), { code: 'ECONNREFUSED' }),
      Object.assign(new Error('getaddrinfo EAI_AGAIN'), { code: 'EAI_AGAIN' }),
      Object.assign(new Error('The operation was aborted'), { name: 'AbortError' }),
      new Error('timed out'),
      new Error('HTTP 503'),
      new Error('HTTP 429'),
    ]
    for (const failure of unavailable) {
      setClientMetadataGetter(async () => {
        throw failure
      })
      const err = await rejection(fetchClientMetadataDocument(ID))
      expect(err, failure.message).to.be.instanceOf(ClientMetadataUnavailableError)
    }
    for (const failure of [new Error('HTTP 404'), new Error('chatgpt.example.com resolves to a non-public address')]) {
      setClientMetadataGetter(async () => {
        throw failure
      })
      const err = await rejection(fetchClientMetadataDocument(ID))
      expect(err, failure.message).to.be.instanceOf(InvalidClientError)
      expect(err, failure.message).not.to.be.instanceOf(ClientMetadataUnavailableError)
    }
    // The key set the same way.
    serve()
    const unreachableKeys = served
    setClientMetadataGetter(async (url) => {
      if (url.href === JWKS_URI) throw new Error('HTTP 502')
      return JSON.stringify(unreachableKeys[url.href])
    })
    const err = await rejection(verifyClientAssertion(doc, request(sign()), AUDIENCES))
    expect(err).to.be.instanceOf(ClientMetadataUnavailableError)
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
