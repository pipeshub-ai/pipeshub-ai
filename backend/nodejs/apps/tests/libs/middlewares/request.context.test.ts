import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { requestContextMiddleware } from '../../../src/libs/middlewares/request.context'
import { currentChannel, getRequestContext, injectRequestHeaders } from '../../../src/libs/context/request-context'

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function createMockRequest(overrides: Record<string, any> = {}): any {
  const getStub = sinon.stub()
  getStub.withArgs('user-agent').returns('test-agent')
  getStub.withArgs('X-Correlation-ID').returns(undefined)
  getStub.withArgs('X-Request-ID').returns(undefined)
  getStub.withArgs('origin').returns(undefined)
  getStub.withArgs('referer').returns(undefined)
  getStub.withArgs('accept-language').returns(undefined)

  return {
    headers: {},
    body: {},
    params: {},
    query: {},
    path: '/test',
    method: 'GET',
    ip: '127.0.0.1',
    protocol: 'http',
    originalUrl: '/test?foo=bar',
    get: getStub,
    ...overrides,
  }
}

function createMockResponse(): any {
  const res: any = {
    status: sinon.stub(),
    json: sinon.stub(),
    send: sinon.stub(),
    setHeader: sinon.stub(),
    getHeader: sinon.stub(),
    headersSent: false,
  }
  res.status.returns(res)
  res.json.returns(res)
  res.send.returns(res)
  res.setHeader.returns(res)
  return res
}

function createMockNext(): sinon.SinonStub {
  return sinon.stub()
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

describe('Request Context Middleware', () => {
  afterEach(() => {
    sinon.restore()
  })

  // -----------------------------------------------------------------------
  // Basic context creation
  // -----------------------------------------------------------------------
  describe('Context creation', () => {
    it('should attach context to req object', () => {
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      requestContextMiddleware(req, res, next)

      expect(req.context).to.exist
      expect(next.calledOnce).to.be.true
    })

    it('should generate a requestId when none is provided', () => {
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      requestContextMiddleware(req, res, next)

      expect(req.context.requestId).to.be.a('string')
      expect(req.context.requestId.length).to.be.greaterThan(0)
      // Backend fallback (mirrors Python new_anon_root): anon-<uuid hex>
      expect(req.context.requestId).to.match(/^anon-[a-f0-9]{32}$/)
    })

    it('sends the request id back in the X-Request-Id response header', () => {
      const req = createMockRequest()
      const res = createMockResponse()

      requestContextMiddleware(req, res, createMockNext())

      expect(res.setHeader.calledOnceWith('X-Request-Id', req.context.requestId)).to.be.true
    })

    it('sends back the id the caller chose, sanitised', () => {
      const getStub = sinon.stub()
      getStub.withArgs('X-Request-ID').returns('my-trace-42')
      const req = createMockRequest({ get: getStub })
      const res = createMockResponse()

      requestContextMiddleware(req, res, createMockNext())

      expect(res.setHeader.calledOnceWith('X-Request-Id', 'my-trace-42')).to.be.true
    })

    it('should use existing X-Request-ID header if provided', () => {
      const getStub = sinon.stub()
      getStub.withArgs('user-agent').returns('test-agent')
      getStub.withArgs('X-Correlation-ID').returns(undefined)
      getStub.withArgs('X-Request-ID').returns('custom-request-id')
      getStub.withArgs('origin').returns(undefined)
      getStub.withArgs('referer').returns(undefined)
      getStub.withArgs('accept-language').returns(undefined)

      const req = createMockRequest({ get: getStub })
      const res = createMockResponse()
      const next = createMockNext()

      requestContextMiddleware(req, res, next)

      expect(req.context.requestId).to.equal('custom-request-id')
    })

    it('drops the user id from a hashed legacy id whole, before the length cap', () => {
      const nano = 'V1StGXR8_Z5jdHi6B-myT'
      const hashed = `sha256:${'a'.repeat(64)}-${nano}`
      const getStub = createMockRequest().get
      getStub.withArgs('X-Request-ID').returns(hashed)
      const req = createMockRequest({ get: getStub })

      requestContextMiddleware(req, createMockResponse(), createMockNext())

      expect(req.context.requestId).to.equal(`web-${nano}`)
    })

    it('should sanitize a forged X-Request-ID before it reaches the context', () => {
      // CR/LF + a fake log line: the wiring must strip it, not store it verbatim.
      const getStub = sinon.stub()
      getStub.withArgs('user-agent').returns('test-agent')
      getStub.withArgs('X-Correlation-ID').returns(undefined)
      getStub.withArgs('X-Request-ID').returns('abc\r\nFAKE 500 error')
      getStub.withArgs('origin').returns(undefined)
      getStub.withArgs('referer').returns(undefined)
      getStub.withArgs('accept-language').returns(undefined)

      const req = createMockRequest({ get: getStub })
      requestContextMiddleware(req, createMockResponse(), createMockNext())

      expect(req.context.requestId).to.equal('abcFAKE500error')
      expect(req.context.requestId).to.not.match(/[\r\n]/)
    })

    it('should regenerate when X-Request-ID is entirely unsafe', () => {
      const getStub = sinon.stub()
      getStub.withArgs('user-agent').returns('test-agent')
      getStub.withArgs('X-Correlation-ID').returns(undefined)
      getStub.withArgs('X-Request-ID').returns('@@@ ///')
      getStub.withArgs('origin').returns(undefined)
      getStub.withArgs('referer').returns(undefined)
      getStub.withArgs('accept-language').returns(undefined)

      const req = createMockRequest({ get: getStub })
      requestContextMiddleware(req, createMockResponse(), createMockNext())

      expect(req.context.requestId).to.match(/^anon-[a-f0-9]{32}$/)
    })

    it('should include correlationId from X-Correlation-ID header', () => {
      const getStub = sinon.stub()
      getStub.withArgs('user-agent').returns('test-agent')
      getStub.withArgs('X-Correlation-ID').returns('correlation-123')
      getStub.withArgs('X-Request-ID').returns(undefined)
      getStub.withArgs('origin').returns(undefined)
      getStub.withArgs('referer').returns(undefined)
      getStub.withArgs('accept-language').returns(undefined)

      const req = createMockRequest({ get: getStub })
      const res = createMockResponse()
      const next = createMockNext()

      requestContextMiddleware(req, res, next)

      expect(req.context.correlationId).to.equal('correlation-123')
      expect(req.context.headers.correlationId).to.equal('correlation-123')
    })

    it('should include timestamp as a number', () => {
      const before = Date.now()
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      requestContextMiddleware(req, res, next)
      const after = Date.now()

      expect(req.context.timestamp).to.be.a('number')
      expect(req.context.timestamp).to.be.at.least(before)
      expect(req.context.timestamp).to.be.at.most(after)
    })
  })

  // -----------------------------------------------------------------------
  // Headers context
  // -----------------------------------------------------------------------
  describe('Headers context', () => {
    it('should capture user-agent header', () => {
      const getStub = sinon.stub()
      getStub.withArgs('user-agent').returns('Mozilla/5.0 Test')
      getStub.withArgs('X-Correlation-ID').returns(undefined)
      getStub.withArgs('X-Request-ID').returns(undefined)
      getStub.withArgs('origin').returns(undefined)
      getStub.withArgs('referer').returns(undefined)
      getStub.withArgs('accept-language').returns(undefined)

      const req = createMockRequest({ get: getStub })
      const res = createMockResponse()
      const next = createMockNext()

      requestContextMiddleware(req, res, next)

      expect(req.context.headers.userAgent).to.equal('Mozilla/5.0 Test')
    })

    it('should default user-agent to "unknown" when not present', () => {
      const getStub = sinon.stub()
      getStub.withArgs('user-agent').returns(undefined)
      getStub.withArgs('X-Correlation-ID').returns(undefined)
      getStub.withArgs('X-Request-ID').returns(undefined)
      getStub.withArgs('origin').returns(undefined)
      getStub.withArgs('referer').returns(undefined)
      getStub.withArgs('accept-language').returns(undefined)

      const req = createMockRequest({ get: getStub })
      const res = createMockResponse()
      const next = createMockNext()

      requestContextMiddleware(req, res, next)

      expect(req.context.headers.userAgent).to.equal('unknown')
    })

    it('should capture clientIp from req.ip', () => {
      const req = createMockRequest({ ip: '192.168.1.1' })
      const res = createMockResponse()
      const next = createMockNext()

      requestContextMiddleware(req, res, next)

      expect(req.context.headers.clientIp).to.equal('192.168.1.1')
    })

    it('should capture origin header', () => {
      const getStub = sinon.stub()
      getStub.withArgs('user-agent').returns('test-agent')
      getStub.withArgs('X-Correlation-ID').returns(undefined)
      getStub.withArgs('X-Request-ID').returns(undefined)
      getStub.withArgs('origin').returns('https://example.com')
      getStub.withArgs('referer').returns(undefined)
      getStub.withArgs('accept-language').returns(undefined)

      const req = createMockRequest({ get: getStub })
      const res = createMockResponse()
      const next = createMockNext()

      requestContextMiddleware(req, res, next)

      expect(req.context.headers.origin).to.equal('https://example.com')
    })

    it('should capture referer header', () => {
      const getStub = sinon.stub()
      getStub.withArgs('user-agent').returns('test-agent')
      getStub.withArgs('X-Correlation-ID').returns(undefined)
      getStub.withArgs('X-Request-ID').returns(undefined)
      getStub.withArgs('origin').returns(undefined)
      getStub.withArgs('referer').returns('https://example.com/page')
      getStub.withArgs('accept-language').returns(undefined)

      const req = createMockRequest({ get: getStub })
      const res = createMockResponse()
      const next = createMockNext()

      requestContextMiddleware(req, res, next)

      expect(req.context.headers.referer).to.equal('https://example.com/page')
    })

    it('should capture accept-language header', () => {
      const getStub = sinon.stub()
      getStub.withArgs('user-agent').returns('test-agent')
      getStub.withArgs('X-Correlation-ID').returns(undefined)
      getStub.withArgs('X-Request-ID').returns(undefined)
      getStub.withArgs('origin').returns(undefined)
      getStub.withArgs('referer').returns(undefined)
      getStub.withArgs('accept-language').returns('en-US,en;q=0.9')

      const req = createMockRequest({ get: getStub })
      const res = createMockResponse()
      const next = createMockNext()

      requestContextMiddleware(req, res, next)

      expect(req.context.headers.language).to.equal('en-US,en;q=0.9')
    })
  })

  // -----------------------------------------------------------------------
  // Meta context
  // -----------------------------------------------------------------------
  describe('Meta context', () => {
    it('should capture path, method, protocol, and originalUrl', () => {
      const req = createMockRequest({
        path: '/api/v1/users',
        method: 'POST',
        protocol: 'https',
        originalUrl: '/api/v1/users?active=true',
      })
      const res = createMockResponse()
      const next = createMockNext()

      requestContextMiddleware(req, res, next)

      expect(req.context.meta.path).to.equal('/api/v1/users')
      expect(req.context.meta.method).to.equal('POST')
      expect(req.context.meta.protocol).to.equal('https')
      expect(req.context.meta.originalUrl).to.equal('/api/v1/users?active=true')
    })
  })

  describe('channels', () => {
    const bound = (headers: Record<string, string>) => {
      const get = sinon.stub()
      for (const [k, v] of Object.entries(headers)) get.withArgs(k).returns(v)
      const req = createMockRequest({ headers, get })
      let seen: { client?: unknown; channel?: unknown } = {}
      requestContextMiddleware(req, createMockResponse(), () => {
        seen = { client: getRequestContext()?.client, channel: currentChannel() }
      })
      return seen
    }

    it('a passed-on channel (a Python callback during an SDK request) is logged, not counted as an SDK request', () => {
      const seen = bound({ 'user-agent': 'python-httpx/0.27.0', 'x-pipeshub-origin-channel': 'sdk' })
      expect(seen.client).to.deep.equal({ channel: 'api' })
      expect(seen.channel).to.equal('sdk')
    })

    it('a caller cannot claim system, on either header', () => {
      const seen = bound({ 'user-agent': 'curl/8', 'x-pipeshub-channel': 'system', 'x-pipeshub-origin-channel': 'system' })
      expect(seen.client).to.deep.equal({ channel: 'api' })
      expect(seen.channel).to.equal('api')
    })
  })

  describe('/mcp relay header', () => {
    it('is forwarded on the service calls the request makes', () => {
      const req = createMockRequest({ headers: { 'x-pipeshub-mcp-relay': 'relay-1' } })
      let forwarded: Record<string, string> = {}
      requestContextMiddleware(req, createMockResponse(), () => {
        forwarded = injectRequestHeaders({})
      })
      expect(forwarded['x-pipeshub-mcp-relay']).to.equal('relay-1')
    })

    it('is not added when the request has none', () => {
      let forwarded: Record<string, string> = {}
      requestContextMiddleware(createMockRequest(), createMockResponse(), () => {
        forwarded = injectRequestHeaders({})
      })
      expect(forwarded).to.not.have.property('x-pipeshub-mcp-relay')
    })
  })

  // -----------------------------------------------------------------------
  // Unique requestId per call
  // -----------------------------------------------------------------------
  describe('Request ID uniqueness', () => {
    it('should generate unique requestIds for different requests', () => {
      const req1 = createMockRequest()
      const req2 = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      requestContextMiddleware(req1, res, next)
      requestContextMiddleware(req2, res, next)

      expect(req1.context.requestId).to.not.equal(req2.context.requestId)
    })
  })
})
