import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { xssSanitizationMiddleware } from '../../../src/libs/middlewares/xss-sanitization.middleware'
import { BadRequestError } from '../../../src/libs/errors/http.errors'
import { Logger } from '../../../src/libs/services/logger.service'
import { AGENT_HARNESS_INTERNAL_PREFIX } from '../../../src/modules/agent-harness/transport/internal-routes'
import { ErrorMiddleware } from '../../../src/libs/middlewares/error.middleware'
import express from 'express'
import http from 'http'
import type { AddressInfo } from 'net'

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function createMockRequest(overrides: Record<string, any> = {}): any {
  return {
    headers: {},
    body: {},
    params: {},
    query: {},
    path: '/api/v1/test',
    method: 'GET',
    ip: '127.0.0.1',
    get: sinon.stub(),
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

describe('XSS Sanitization Middleware', () => {
  let loggerInstance: Logger

  beforeEach(() => {
    loggerInstance = Logger.getInstance()
    sinon.stub(loggerInstance, 'error')
    sinon.stub(loggerInstance, 'warn')
    sinon.stub(loggerInstance, 'debug')
    sinon.stub(loggerInstance, 'info')
  })

  afterEach(() => {
    sinon.restore()
  })

  // -----------------------------------------------------------------------
  // Happy path - clean data passes through
  // -----------------------------------------------------------------------
  describe('Clean data', () => {
    it('should call next() with clean body data', () => {
      const req = createMockRequest({
        body: { name: 'Alice', age: 30 },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
      expect(req.body.name).to.equal('Alice')
      expect(req.body.age).to.equal(30)
    })

    it('should call next() with clean query data', () => {
      const req = createMockRequest({
        query: { search: 'hello world', page: '1' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
    })

    it('should call next() with clean params data', () => {
      const req = createMockRequest({
        params: { id: '123' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
    })

    it('should call next() when body is empty', () => {
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
    })

    it('should preserve numeric and boolean values', () => {
      const req = createMockRequest({
        body: { count: 42, active: true, ratio: 3.14 },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(req.body.count).to.equal(42)
      expect(req.body.active).to.equal(true)
      expect(req.body.ratio).to.equal(3.14)
    })

    it('should preserve null and undefined values', () => {
      const req = createMockRequest({
        body: { a: null, b: undefined },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(req.body.a).to.be.null
      expect(req.body.b).to.be.undefined
    })
  })

  // -----------------------------------------------------------------------
  // XSS detection - body
  // -----------------------------------------------------------------------
  describe('XSS detection in body', () => {
    it('should reject body with <script> tag', () => {
      const req = createMockRequest({
        body: { name: '<script>alert("xss")</script>' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(BadRequestError)
    })

    it('should reject body with <img onerror> payload', () => {
      const req = createMockRequest({
        body: { avatar: '<img src=x onerror="alert(1)">' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(BadRequestError)
    })

    it('should reject body with javascript: protocol', () => {
      const req = createMockRequest({
        body: { link: 'javascript:alert(1)' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(BadRequestError)
    })

    it('should reject body with <iframe> tag', () => {
      const req = createMockRequest({
        body: { content: '<iframe src="https://evil.com"></iframe>' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(BadRequestError)
    })

    it('should reject body with event handler attributes', () => {
      const req = createMockRequest({
        body: { bio: 'Hello <div onmouseover="steal()">' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(BadRequestError)
    })

    it('should reject nested XSS in body objects', () => {
      const req = createMockRequest({
        body: { user: { profile: { bio: '<script>steal()</script>' } } },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(BadRequestError)
    })

    it('should reject XSS in arrays within body', () => {
      const req = createMockRequest({
        body: { tags: ['safe', '<script>evil()</script>'] },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(BadRequestError)
    })

    it('should reject encoded script tags', () => {
      const req = createMockRequest({
        body: { name: '%3cscript%3ealert(1)%3c/script%3e' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(BadRequestError)
    })
  })

  // -----------------------------------------------------------------------
  // XSS detection - query
  // -----------------------------------------------------------------------
  describe('XSS detection in query', () => {
    it('should reject query with XSS payload', () => {
      const req = createMockRequest({
        query: { search: '<script>alert("xss")</script>' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(BadRequestError)
    })
  })

  // -----------------------------------------------------------------------
  // XSS detection - params
  // -----------------------------------------------------------------------
  describe('XSS detection in params', () => {
    it('should reject params with XSS payload', () => {
      const req = createMockRequest({
        params: { id: '<svg onload=alert(1)>' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(BadRequestError)
    })
  })

  // -----------------------------------------------------------------------
  // Bypass paths
  // -----------------------------------------------------------------------
  describe('Bypass paths', () => {
    it('should skip validation for POST to /api/v1/agents/ paths', () => {
      const req = createMockRequest({
        path: '/api/v1/agents/create',
        method: 'POST',
        body: { content: '<script>alert(1)</script>' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
    })

    it('should skip validation for PUT to /api/v1/agents/ paths', () => {
      const req = createMockRequest({
        path: '/api/v1/agents/update',
        method: 'PUT',
        body: { content: '<script>alert(1)</script>' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
    })

    it('passes the files and manifest of a pushed repository through, but not its name or any other path under it', () => {
      for (const [path, method, exempt] of [
        ['/api/v1/local-repos/key12345/files', 'PUT', true],
        ['/api/v1/local-repos/key12345/manifest', 'POST', true],
        ['/api/v1/local-repos/key12345', 'PUT', false],
        ['/api/v1/local-repos/key12345/commit', 'POST', false],
        ['/api/v1/local-repos/key12345/files/', 'PUT', true],
        ['/api/v1/Local-Repos/key12345/FILES', 'PUT', true],
        ['/api/v1/local-repos/key12345/manifest/', 'POST', true],
        ['/api/v1/local-repos/key12345/files/extra', 'PUT', false],
        ['/api/v1/local-repos/key12345/files', 'GET', false],
      ] as const) {
        const req = createMockRequest({ path, method, body: { name: '<img src=x onerror=alert(1)>' } })
        const next = createMockNext()

        xssSanitizationMiddleware(req, createMockResponse(), next)

        const passed = next.calledOnce && next.firstCall.args.length === 0
        expect(passed, `${method} ${path}`).to.equal(exempt)
      }
    })

    it('should skip validation for POST to /api/v1/conversations/ paths', () => {
      const req = createMockRequest({
        path: '/api/v1/conversations/new',
        method: 'POST',
        body: { message: '<script>alert(1)</script>' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
    })

    it('should skip validation for POST and PUT to the worker-only agent-harness routes', () => {
      for (const method of ['POST', 'PUT']) {
        const html = '<p>result</p><script>alert(1)</script>'
        const req = createMockRequest({
          path: `${AGENT_HARNESS_INTERNAL_PREFIX}/runs/run-1/commit`,
          method,
          body: { events: [{ data: { receipt: { body: html } } }] },
        })
        const next = createMockNext()
        xssSanitizationMiddleware(req, createMockResponse(), next)
        expect(next.calledOnce).to.be.true
        expect(next.firstCall.args).to.have.length(0)
        expect(req.body.events[0].data.receipt.body).to.equal(html)
      }
    })

    it('should still validate the browser-facing agent-harness routes and look-alike prefixes', () => {
      for (const path of [
        '/api/v1/agent-harness/sessions/s-1/runs',
        `${AGENT_HARNESS_INTERNAL_PREFIX}x/runs/run-1/commit`,
        AGENT_HARNESS_INTERNAL_PREFIX,
      ]) {
        const req = createMockRequest({ path, method: 'POST', body: { text: '<script>alert(1)</script>' } })
        const next = createMockNext()
        xssSanitizationMiddleware(req, createMockResponse(), next)
        expect(next.calledOnce, path).to.be.true
        expect(next.firstCall.args[0], path).to.be.instanceOf(BadRequestError)
      }
    })

    it('should still validate query strings on the worker-only routes (GET)', () => {
      const req = createMockRequest({
        path: `${AGENT_HARNESS_INTERNAL_PREFIX}/runs/run-1/content`,
        method: 'GET',
        query: { ref: '<script>alert(1)</script>' },
      })
      const next = createMockNext()
      xssSanitizationMiddleware(req, createMockResponse(), next)
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError)
    })

    it('passes an API toolset spec and credentials through unchanged', () => {
      const spec = 'info:\n  description: >\n    Tickets & <b>comments</b>\n'
      const res = createMockResponse()
      for (const [method, path, body] of [
        ['POST', '/api/v1/api-toolsets/validate', { spec }],
        ['POST', '/api/v1/api-toolsets/instances', { name: 'Acme', spec }],
        ['PUT', '/api/v1/api-toolsets/instances/abc', { name: 'Acme', spec }],
        ['PUT', '/api/v1/api-toolsets/instances/abc/credentials', { apiKey: 'k<&>y' }],
      ] as const) {
        const req = createMockRequest({ path, method, body: { ...body } })
        const next = createMockNext()
        xssSanitizationMiddleware(req, res, next)
        expect(next.firstCall.args, `${method} ${path}`).to.have.length(0)
        expect(req.body, `${method} ${path}`).to.deep.equal(body)
      }
    })

    it('passes a license file through unchanged, and only on its install route', () => {
      const body = { license: { license: { url: 'https://pipeshub.example', licensee: 'A & B <x>' } } }
      const res = createMockResponse()
      const req = createMockRequest({ path: '/api/v1/license', method: 'POST', body: structuredClone(body) })
      const next = createMockNext()
      xssSanitizationMiddleware(req, res, next)
      expect(next.firstCall.args).to.have.length(0)
      expect(req.body).to.deep.equal(body)

      // The router also reaches the install handler with a trailing slash or another letter case.
      for (const path of ['/api/v1/license/', '/API/v1/License']) {
        const same = createMockRequest({ path, method: 'POST', body: structuredClone(body) })
        const nextSame = createMockNext()
        xssSanitizationMiddleware(same, res, nextSame)
        expect(nextSame.firstCall.args).to.have.length(0)
        expect(same.body).to.deep.equal(body)
      }

      // Anywhere else the same body is checked as usual: rewritten or refused, never passed through as sent.
      const elsewhere = createMockRequest({ path: '/api/v1/license/other', method: 'POST', body: structuredClone(body) })
      const nextElsewhere = createMockNext()
      xssSanitizationMiddleware(elsewhere, res, nextElsewhere)
      const refused = nextElsewhere.called && nextElsewhere.firstCall.args.length > 0
      expect(refused || JSON.stringify(elsewhere.body) !== JSON.stringify(body)).to.be.true
    })

    it('passes an MCP server logo through and checks the same string anywhere else', () => {
      // Base64 whose last segment reads like an event handler (`/onAb=`).
      const logo = `data:image/png;base64,iVBORw0KGgo${'A'.repeat(120_000)}/onAb=`
      const res = createMockResponse()

      const req = createMockRequest({ path: '/api/v1/mcp-servers/instances/abc/logo', method: 'PUT', body: { logo } })
      const next = createMockNext()
      xssSanitizationMiddleware(req, res, next)
      expect(next.firstCall.args).to.have.length(0)
      expect(req.body.logo).to.equal(logo)

      for (const [method, path] of [
        ['PUT', '/api/v1/mcp-servers/instances/abc'],
        ['POST', '/api/v1/mcp-servers/instances/abc/logo'],
        ['PUT', '/api/v1/mcp-servers/instances/abc/logo/extra'],
      ] as const) {
        const other = createMockRequest({ path, method, body: { logo } })
        const otherNext = createMockNext()
        xssSanitizationMiddleware(other, res, otherNext)
        expect(otherNext.firstCall.args[0], `${method} ${path}`).to.be.instanceOf(BadRequestError)
      }
    })

    it('should skip validation for POST to /api/v1/skills/import/finalize', () => {
      const req = createMockRequest({
        path: '/api/v1/skills/import/finalize',
        method: 'POST',
        body: {
          content: '<html><body><script>alert(1)</script></body></html>',
          resources: [{ path: 'scripts/preview.js', content: '<div onclick="x()">hi</div>' }],
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
      expect(req.body.content).to.include('<script>')
    })

    it('should skip validation for POST to /api/v1/skills (create)', () => {
      const req = createMockRequest({
        path: '/api/v1/skills',
        method: 'POST',
        body: { name: 'pptx', content: 'Use <html> slides' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
    })

    it('should skip validation for PUT and PATCH to /api/v1/skills/:name', () => {
      const res = createMockResponse()

      const putReq = createMockRequest({
        path: '/api/v1/skills/pptx',
        method: 'PUT',
        body: { content: '<svg></svg>' },
      })
      const putNext = createMockNext()
      xssSanitizationMiddleware(putReq, res, putNext)
      expect(putNext.calledOnce).to.be.true
      expect(putNext.firstCall.args).to.have.length(0)

      const patchReq = createMockRequest({
        path: '/api/v1/skills/pptx/body',
        method: 'PATCH',
        body: { content: '<iframe src="x"></iframe>' },
      })
      const patchNext = createMockNext()
      xssSanitizationMiddleware(patchReq, res, patchNext)
      expect(patchNext.calledOnce).to.be.true
      expect(patchNext.firstCall.args).to.have.length(0)
    })

    it('should NOT skip validation for GET to /api/v1/skills', () => {
      const req = createMockRequest({
        path: '/api/v1/skills',
        method: 'GET',
        query: { q: '<script>alert(1)</script>' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(BadRequestError)
    })

    it('should NOT skip validation for GET to /api/v1/agents/ paths', () => {
      const req = createMockRequest({
        path: '/api/v1/agents/',
        method: 'GET',
        query: { name: '<script>alert(1)</script>' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(BadRequestError)
    })
  })

  it('leaves the search of the agents list and of the dashboards list as typed, and still checks their other query values', () => {
    for (const path of ['/api/v1/agents', '/api/v1/dashboards', '/api/v1/Dashboards/', '/api/v1/dashboards//'])
    for (const search of ['<b>', 'onboarding=2026', 'a < b > c']) {
      const req = createMockRequest({ path, query: { search, sort_by: 'name' } })
      const next = createMockNext()
      xssSanitizationMiddleware(req, createMockResponse(), next, true)
      expect(next.firstCall.args, search).to.have.length(0)
      expect(req.query).to.deep.equal({ search, sort_by: 'name' })
    }
    for (const [path, query] of [
      ['/api/v1/agents', { search: 'a', sort_by: '<b>' }],
      ['/api/v1/dashboards', { search: 'a', page: '<b>' }],
      ['/api/v1/dashboards/k1', { search: '<b>' }],
      ['/api/v1/agents/k1/conversations', { search: '<b>' }],
    ] as const) {
      const next = createMockNext()
      xssSanitizationMiddleware(createMockRequest({ path, query }), createMockResponse(), next, true)
      expect(next.firstCall.args[0], path).to.be.instanceOf(BadRequestError)
    }
  })

  it('leaves what is posted to dashboards as sent, in every spelling of the address that is served', () => {
    const body = { definition: { title: 'a < b & "c" <b>bold</b>' } }
    const say = (path: string, method: string, served: boolean): unknown => {
      const req = createMockRequest({ path, method, body: structuredClone(body) })
      const next = createMockNext()
      xssSanitizationMiddleware(req, createMockResponse(), next, served)
      return next.firstCall.args[0] ?? req.body
    }
    for (const path of ['', '/', '//', '/preview', '//preview', '/k1', '//k1', '/K1/', '/k1/results', '//k1//results/'])
      for (const method of ['POST', 'PUT']) expect(say(`/api/v1/dashboards${path}`, method, true), path).to.deep.equal(body)
    for (const [path, method] of [['/k1/a/b', 'POST'], ['/k1', 'PATCH'], ['z', 'POST']] as const)
      expect(say(`/api/v1/dashboards${path}`, method, true), path).to.be.instanceOf(BadRequestError)
  })

  it('checks an address of dashboards as any other where the build does not serve them', () => {
    for (const [method, more] of [['POST', { body: { definition: { title: '<b>' } } }], ['GET', { query: { search: '<b>' } }]] as const) {
      const said = ['/api/v1/dashboards', '/api/v1/dashboardz'].map((path) => {
        const next = createMockNext()
        xssSanitizationMiddleware(createMockRequest({ path, method, ...more }), createMockResponse(), next, false)
        return String(next.firstCall.args[0])
      })
      expect(said[0]).to.equal(said[1]).and.to.contain('HTML')
    }
  })

  // -----------------------------------------------------------------------
  // Buffer body handling
  // -----------------------------------------------------------------------
  describe('Buffer body handling', () => {
    it('should skip validation when body is a Buffer', () => {
      const req = createMockRequest({
        body: Buffer.from('binary content'),
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
    })
  })

  // -----------------------------------------------------------------------
  // Multer file object handling
  // -----------------------------------------------------------------------
  describe('Multer file object handling', () => {
    it('should skip validation for objects that look like multer file uploads', () => {
      const req = createMockRequest({
        body: {
          file: {
            fieldname: 'file',
            originalname: 'test.txt',
            buffer: Buffer.from('file content'),
            mimetype: 'text/plain',
            size: 12,
          },
          name: 'safe string',
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
    })
  })

  // -----------------------------------------------------------------------
  // Special types
  // -----------------------------------------------------------------------
  describe('Special types', () => {
    it('should preserve Date objects', () => {
      const date = new Date()
      const req = createMockRequest({
        body: { created: date },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
    })

    it('should handle array body (skip validation since it checks for non-array objects)', () => {
      const req = createMockRequest({
        body: ['item1', 'item2'],
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
    })

    it('should preserve Buffer objects in body', () => {
      const req = createMockRequest({
        body: { data: 'text', buf: Buffer.from('binary') },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
    })

    it('should preserve RegExp objects in body', () => {
      const req = createMockRequest({
        body: { pattern: /test/gi, name: 'safe' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
    })

    it('should preserve Error objects in body', () => {
      const req = createMockRequest({
        body: { err: new Error('test error'), name: 'safe' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
    })

    it('should handle numeric body value (non-object)', () => {
      const req = createMockRequest({
        body: 42,
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
    })

    it('should handle string body value (non-object)', () => {
      const req = createMockRequest({
        body: 'just a string',
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
    })

    it('should preserve multer file object in sanitizeValue (with buffer)', () => {
      const req = createMockRequest({
        body: {
          file: {
            fieldname: 'avatar',
            originalname: 'photo.jpg',
            buffer: Buffer.from('file data'),
            mimetype: 'image/jpeg',
            size: 1024,
          },
          description: 'profile photo',
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
      // The file object should be preserved
      expect(req.body.file).to.have.property('fieldname', 'avatar')
      expect(req.body.file.buffer).to.be.instanceOf(Buffer)
    })

    it('should handle arrays in body objects', () => {
      const req = createMockRequest({
        body: { items: ['safe', 'also safe'], count: 2 },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
    })

    it('should handle nested arrays in query', () => {
      const req = createMockRequest({
        query: { tags: ['safe1', 'safe2'] },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
    })

    it('should handle empty string values', () => {
      const req = createMockRequest({
        body: { name: '' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
    })
  })

  // -----------------------------------------------------------------------
  // A body that cannot be checked
  // -----------------------------------------------------------------------
  describe('a body that cannot be checked', () => {
    const refused = (body: any) => {
      const next = createMockNext()
      xssSanitizationMiddleware(createMockRequest({ body }), createMockResponse(), next)
      expect(next.calledOnce).to.be.true
      return next.firstCall.args[0]
    }

    it('is refused when reading it fails, not let through', () => {
      const body: any = { safe: 'value' }
      Object.defineProperty(body, 'bad', {
        get() { throw new TypeError('unexpected getter error') },
        enumerable: true,
      })
      expect(refused(body)).to.be.instanceOf(BadRequestError)
    })

    it('is refused when it is nested deeper than the call stack', () => {
      let body: any = { text: '<script>alert(1)</script>' }
      for (let i = 0; i < 200_000; i++) body = { a: body }
      expect(refused(body)).to.be.instanceOf(BadRequestError)
    })

    it('is checked although it names itself a file: only bytes tell an uploaded one', () => {
      const claimed = { fieldname: 'f', originalname: 'x.txt', note: '<script>alert(1)</script>' }
      expect(refused({ item: claimed })).to.be.instanceOf(BadRequestError)
    })
  })

  // -----------------------------------------------------------------------
  // SVG and embed tags
  // -----------------------------------------------------------------------
  describe('SVG and embed XSS vectors', () => {
    it('should reject <svg> tag in body', () => {
      const req = createMockRequest({
        body: { content: '<svg onload="alert(1)">' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(BadRequestError)
    })

    it('should reject <embed> tag in body', () => {
      const req = createMockRequest({
        body: { content: '<embed src="data:text/html,<script>alert(1)</script>">' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(BadRequestError)
    })

    it('should reject <object> tag in body', () => {
      const req = createMockRequest({
        body: { content: '<object data="javascript:alert(1)"></object>' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(BadRequestError)
    })
  })

  // -----------------------------------------------------------------------
  // data: protocol
  // -----------------------------------------------------------------------
  describe('data: protocol XSS', () => {
    it('should reject data:text/html payloads', () => {
      const req = createMockRequest({
        body: { link: 'data: text/html,<script>alert(1)</script>' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      xssSanitizationMiddleware(req, res, next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(BadRequestError)
    })
  })
  // -----------------------------------------------------------------------
  // The rejection says which field was refused and why, so a caller whose
  // text merely contains something like `<id>` can tell what to change.
  // -----------------------------------------------------------------------
  describe('Rejection message', () => {
    let server: http.Server
    let baseUrl: string

    before(async () => {
      const app = express()
      app.use(express.json())
      app.use(xssSanitizationMiddleware)
      app.all('*', (_req, res) => {
        res.status(200).json({ ok: true })
      })
      app.use(ErrorMiddleware.handleError())
      server = await new Promise<http.Server>((resolve) => {
        const s = app.listen(0, '127.0.0.1', () => resolve(s))
      })
      baseUrl = `http://127.0.0.1:${(server.address() as AddressInfo).port}`
    })

    after(async () => {
      await new Promise<void>((resolve) => server.close(() => resolve()))
    })

    const post = async (path: string, body: unknown) => {
      const resp = await fetch(`${baseUrl}${path}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      })
      return { status: resp.status, body: (await resp.json()) as any }
    }

    it('names the body field and explains that <id> counts as a tag', async () => {
      const { status, body } = await post('/api/v1/knowledgeBase', {
        name: 'cite [Summary of <id>]',
      })

      expect(status).to.equal(400)
      expect(body.error.message).to.include('"name"')
      expect(body.error.message).to.include('such as <id>')
    })

    it('names the nested field of an MCP tool call', async () => {
      const { status, body } = await post('/mcp', {
        jsonrpc: '2.0',
        id: 1,
        method: 'tools/call',
        params: {
          name: 'pipeshub_chat',
          arguments: { query: 'Any bugs?', conversationId: '<id>' },
        },
      })

      expect(status).to.equal(400)
      expect(body.error.message).to.include('"params.arguments.conversationId"')
    })

    it('names a query-string parameter as one', async () => {
      const resp = await fetch(
        `${baseUrl}/api/v1/users?search=${encodeURIComponent('<b>x</b>')}`,
      )
      const body = (await resp.json()) as any

      expect(resp.status).to.equal(400)
      expect(body.error.message).to.include('query parameter "search"')
    })

    it('names a route parameter as a URL parameter', () => {
      const req = createMockRequest({ params: { id: '<svg onload=alert(1)>' } })
      const next = createMockNext()

      xssSanitizationMiddleware(req, createMockResponse(), next)

      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(BadRequestError)
      expect(error.message).to.include('URL parameter "id"')
    })

    it('names the field but gives no <id> hint when nothing is tag-shaped', async () => {
      const { status, body } = await post('/api/v1/search', {
        url: 'javascript:alert(1)',
      })

      expect(status).to.equal(400)
      expect(body.error.message).to.include('"url"')
      expect(body.error.message).not.to.include('<id>')
      expect(body.error.message).to.include('javascript:')
    })

    it('gives no <id> hint for an event handler without a tag', async () => {
      const { status, body } = await post('/api/v1/search', {
        note: 'click onclick=alert(1)',
      })

      expect(status).to.equal(400)
      expect(body.error.message).to.include('"note"')
      expect(body.error.message).not.to.include('<id>')
    })

    it('names an encoded script tag rather than tags or javascript: links', async () => {
      const { status, body } = await post('/api/v1/knowledgeBase', {
        name: '&lt;script&gt;alert(1)&lt;/script&gt;',
      })

      expect(status).to.equal(400)
      expect(body.error.message).to.include('"name"')
      expect(body.error.message).to.include('&lt;script')
      expect(body.error.message).not.to.include('<id>')
      expect(body.error.message).not.to.include('javascript:')
    })

    it('says an over-long value is too long rather than that it holds HTML', async () => {
      const { status, body } = await post('/api/v1/search', {
        text: 'a'.repeat(100001),
      })

      expect(status).to.equal(400)
      expect(body.error.message).to.include('"text"')
      expect(body.error.message).to.include('too long')
      expect(body.error.message).not.to.include('<id>')
    })

    it('does not repeat a field name that is itself markup', async () => {
      const { status, body } = await post('/api/v1/search', {
        '<img src=x onerror=alert(1)>': '<b>bold</b>',
      })

      expect(status).to.equal(400)
      expect(body.error.message).not.to.include('<img')
      expect(body.error.message).not.to.include('onerror')
    })
  })

  // -----------------------------------------------------------------------
  // Chat and search questions: free text, passed through unchanged
  // -----------------------------------------------------------------------
  describe('Chat and search questions', () => {
    let server: http.Server
    let baseUrl: string

    before(async () => {
      const app = express()
      // Same body limit as the app (src/app.ts), so long questions reach the middleware.
      app.use(express.json({ limit: '10mb' }))
      app.use(xssSanitizationMiddleware)
      // Echo the body as the route handler would receive it.
      app.all('*', (req, res) => {
        res.status(200).json({ received: req.body })
      })
      app.use(ErrorMiddleware.handleError())
      server = await new Promise<http.Server>((resolve) => {
        const s = app.listen(0, '127.0.0.1', () => resolve(s))
      })
      baseUrl = `http://127.0.0.1:${(server.address() as AddressInfo).port}`
    })

    after(async () => {
      await new Promise<void>((resolve) => server.close(() => resolve()))
    })

    const post = async (path: string, body: unknown) => {
      const resp = await fetch(`${baseUrl}${path}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      })
      return { status: resp.status, body: (await resp.json()) as any }
    }

    const toolCall = (name: string, args: Record<string, unknown>) => ({
      jsonrpc: '2.0',
      id: 1,
      method: 'tools/call',
      params: { name, arguments: args },
    })

    const question = 'cite [Summary of <id>] and List<String>'

    it('accepts <id> in the question of an MCP pipeshub_chat call, unchanged', async () => {
      const { status, body } = await post('/mcp', toolCall('pipeshub_chat', { query: question }))

      expect(status).to.equal(200)
      expect(body.received.params.arguments.query).to.equal(question)
    })

    it('accepts <id> in the question of an MCP pipeshub_search call, unchanged', async () => {
      const { status, body } = await post('/mcp', toolCall('pipeshub_search', { query: question, limit: 5 }))

      expect(status).to.equal(200)
      expect(body.received.params.arguments.query).to.equal(question)
    })

    it("R36-COVER: a schedule's prompt reaches its runs as typed (a < b, code with <<); its other fields are still checked", async () => {
      const prompt = 'flag rows where a < b\nb.append(x * (64 << 20)) and cite [Summary of <id>]'
      const made = await post('/api/v1/agent-harness/schedules', { name: 'nightly', input: { query: prompt } })
      expect(made.status).to.equal(200)
      expect(made.body.received.input.query).to.equal(prompt)
      const named = await post('/api/v1/agent-harness/schedules', { name: '<b>nightly</b>', input: { query: 'q' } })
      expect(named.status).to.equal(400)
    })

    it('accepts <id> in the query of POST /api/v1/search, which MCP search calls, unchanged', async () => {
      const { status, body } = await post('/api/v1/search', { query: question, limit: 5 })

      expect(status).to.equal(200)
      expect(body.received.query).to.equal(question)
    })

    it('accepts <id> in the pattern of an MCP pipeshub_grep call and the query of pipeshub_search_entities, unchanged', async () => {
      const grep = await post('/mcp', toolCall('pipeshub_grep', { pattern: 'List<String>', regex: false }))
      expect(grep.status).to.equal(200)
      expect(grep.body.received.params.arguments.pattern).to.equal('List<String>')

      const entities = await post('/mcp', toolCall('pipeshub_search_entities', { query: question }))
      expect(entities.status).to.equal(200)
      expect(entities.body.received.params.arguments.query).to.equal(question)
    })

    it('accepts source text in the MCP code tools\' fields, unchanged, but not in their other fields', async () => {
      const cases: Array<[string, Record<string, string>]> = [
        ['pipeshub_code_semantic_search', { query: 'File "<module>", line 3: ForeignKey(on_delete=CASCADE)' }],
        ['pipeshub_code_search', { pattern: 'vector<int>::push_back', path: 'src/a<b>.cpp' }],
        ['pipeshub_code_read', { qualified_name: 'operator<<', file_path: 'src/a<b>.cpp' }],
        ['pipeshub_code_outline', { file_path: 'src/a<b>.cpp' }],
      ]
      for (const [tool, args] of cases) {
        const ok = await post('/mcp', toolCall(tool, { repo: 'r', ...args }))
        expect(ok.status, tool).to.equal(200)
        expect(ok.body.received.params.arguments, tool).to.include(args)

        const bad = await post('/mcp', toolCall(tool, { ...args, repo: '<script>alert(1)</script>' }))
        expect(bad.status, tool).to.equal(400)
      }
    })

    it('accepts markup in the pattern of POST /api/v1/search/grep, unchanged, but not in its other fields', async () => {
      const ok = await post('/api/v1/search/grep', { pattern: '<div class="x">' })
      expect(ok.status).to.equal(200)
      expect(ok.body.received.pattern).to.equal('<div class="x">')

      const bad = await post('/api/v1/search/grep', { pattern: 'x', paths: ['<script>alert(1)</script>'] })
      expect(bad.status).to.equal(400)
    })

    it('accepts source text in the code search, read and resolve fields, unchanged, but not in their other fields', async () => {
      const cases: Array<[string, Record<string, string>]> = [
        ['/api/v1/code-graph/search', { pattern: 'vector<int>::push_back', path: 'src/a<b>.cpp' }],
        ['/api/v1/code-graph/semantic-search', { query: 'where is List<String> built' }],
        ['/api/v1/code-graph/read', { qualified_name: 'operator<<', file_path: 'src/x.cpp' }],
        ['/api/v1/code-graph/outline', { file_path: 'src/a<b>.cpp' }],
        ['/api/v1/graph/resolve', { qualifiedName: 'Map<K, V>::get', filePath: 'src/a<b>.java' }],
      ]
      for (const [route, fields] of cases) {
        const ok = await post(route, fields)
        expect(ok.status, route).to.equal(200)
        for (const [key, value] of Object.entries(fields)) {
          expect(ok.body.received[key], `${route} ${key}`).to.equal(value)
        }
        const bad = await post(route, { ...fields, repo: '<script>alert(1)</script>' })
        expect(bad.status, `${route} other field`).to.equal(400)
      }
    })

    it('accepts <id> in the query of POST /api/v1/search/entities, unchanged, but not in its other fields', async () => {
      const ok = await post('/api/v1/search/entities', { query: question })
      expect(ok.status).to.equal(200)
      expect(ok.body.received.query).to.equal(question)

      const bad = await post('/api/v1/search/entities', { query: 'x', namedEntityKinds: ['<script>alert(1)</script>'] })
      expect(bad.status).to.equal(400)
    })

    it('accepts <id> in the query of POST /api/v1/retrieve, unchanged', async () => {
      const { status, body } = await post('/api/v1/retrieve', { query: question, limit: 5 })

      expect(status).to.equal(200)
      expect(body.received.query).to.equal(question)
    })

    it('still refuses a script tag in the filters of POST /api/v1/retrieve', async () => {
      const { status } = await post('/api/v1/retrieve', {
        query: question,
        filters: { apps: ['<script>alert(1)</script>'] },
      })

      expect(status).to.equal(400)
    })

    it('still refuses a script tag in another argument of an MCP chat call', async () => {
      const { status, body } = await post(
        '/mcp',
        toolCall('pipeshub_chat', {
          query: question,
          filters: { apps: ['<script>alert(1)</script>'] },
        }),
      )

      expect(status).to.equal(400)
      expect(body.error.message).to.include('"params.arguments.filters.apps[0]"')
    })

    it('still refuses a script tag in another field of POST /api/v1/search', async () => {
      const { status, body } = await post('/api/v1/search', {
        query: question,
        filters: { kb: ['<script>alert(1)</script>'] },
      })

      expect(status).to.equal(400)
      expect(body.error.message).to.include('"filters.kb[0]"')
    })

    it('still refuses a script tag elsewhere in the MCP request', async () => {
      const call = toolCall('pipeshub_chat', { query: question }) as any
      call.params._meta = { note: '<script>alert(1)</script>' }

      const { status, body } = await post('/mcp', call)

      expect(status).to.equal(400)
      expect(body.error.message).to.include('"params._meta.note"')
    })

    it('still refuses a question over 100,000 characters as too long', async () => {
      const tooLong = 'a'.repeat(100001)
      const cases = [
        ['/mcp', toolCall('pipeshub_chat', { query: tooLong }), '"params.arguments.query"'],
        ['/mcp', toolCall('pipeshub_search', { query: tooLong }), '"params.arguments.query"'],
        ['/api/v1/search', { query: tooLong }, '"query"'],
      ] as const

      for (const [path, payload, field] of cases) {
        const { status, body } = await post(path, payload)

        expect(status).to.equal(400)
        expect(body.error.message).to.include(field)
        expect(body.error.message).to.include('more than 100,000 characters')
      }
    })

    it('accepts a question of exactly 100,000 characters', async () => {
      const longest = 'a'.repeat(99995) + ' <id>'
      const { status, body } = await post('/mcp', toolCall('pipeshub_chat', { query: longest }))

      expect(status).to.equal(200)
      expect(body.received.params.arguments.query).to.equal(longest)
    })

    it('still checks the query of any other MCP tool', async () => {
      const { status, body } = await post(
        '/mcp',
        toolCall('pipeshub_get_record_content', { query: '<id>' }),
      )

      expect(status).to.equal(400)
      expect(body.error.message).to.include('"params.arguments.query"')
    })

    it('still checks a query that is not a string', async () => {
      const { status } = await post(
        '/mcp',
        toolCall('pipeshub_chat', { query: { text: '<script>alert(1)</script>' } }),
      )

      expect(status).to.equal(400)
    })

    it('does not pass through a top-level key that only looks like the question path', async () => {
      const call = toolCall('pipeshub_chat', { query: question }) as any
      call['params.arguments.query'] = '<script>alert(1)</script>'

      const { status } = await post('/mcp', call)

      expect(status).to.equal(400)
    })

    it('still checks a field named query on other routes', async () => {
      const { status, body } = await post('/api/v1/knowledgeBase', { query: '<id>' })

      expect(status).to.equal(400)
      expect(body.error.message).to.include('"query"')
    })

    it('still checks a search query sent as a URL query parameter', async () => {
      const resp = await fetch(
        `${baseUrl}/api/v1/search?query=${encodeURIComponent('<id>')}`,
      )

      expect(resp.status).to.equal(400)
    })

    it('passes the OpenAI-compatible chat through unchanged, and only its two chat routes', async () => {
      const sent = {
        messages: [{ role: 'user', content: 'is 5 > 3? <script>alert(1)</script> & List<String>' }],
      }
      for (const path of ['/api/v1/openai/chat/completions', '/api/v1/openai/responses', '/api/v1/openai/responses/']) {
        const { status, body } = await post(path, sent)
        expect(status, path).to.equal(200)
        expect(body.received, path).to.deep.equal(sent)
      }
      expect((await post('/api/v1/openai/files', sent)).status).to.equal(400)
      expect((await post('/api/v1/openai/responses/x', sent)).status).to.equal(400)
    })

    it('never refuses the address of a page, and still checks everything the server answers itself', async () => {
      const query = `?q=${encodeURIComponent('<b>Ada</b>')}`
      for (const page of ['/', '/chat', '/login', '/oauth/authorize', '/apiary', '/versions']) {
        expect((await fetch(`${baseUrl}${page}${query}`)).status, page).to.equal(200)
      }
      for (const path of ['/api/v1/users', '/API/v1/users', '/mcp', '/v1/models', '/slack/events', '/.well-known/x']) {
        expect((await fetch(`${baseUrl}${path}${query}`)).status, path).to.equal(400)
      }
      // A page is only ever loaded: anything sent is checked wherever it goes.
      expect((await post('/chat', { note: '<b>x</b>' })).status).to.equal(400)
    })

    it('leaves the web chat route as it was: skipped entirely', async () => {
      const { status, body } = await post('/api/v1/conversations/stream', {
        query: question,
        note: '<b>kept</b>',
      })

      expect(status).to.equal(200)
      expect(body.received.query).to.equal(question)
      expect(body.received.note).to.equal('<b>kept</b>')
    })

    // Seen on Claude: citing Slack messages failed with 400 because a quote
    // held Slack's own markup, `<!here>`.
    describe('quotes of an MCP pipeshub_show_citations call', () => {
      const slack = '<!here> bug bash at 5 -> <@U0B19K8BWHX> see <https://pipeshub.test/x|the page>'
      const cite = '7ada7d80-62c4-425c-a125-d65a1ea3101a..0...n'

      it('accepts Slack markup in every quote, unchanged', async () => {
        const { status, body } = await post('/mcp', toolCall('pipeshub_show_citations', {
          citations: [{ cite, quote: slack }, { cite, quote: '<!channel> starts at 6' }, { cite }],
        }))

        expect(status).to.equal(200)
        expect(body.received.params.arguments.citations).to.deep.equal([
          { cite, quote: slack }, { cite, quote: '<!channel> starts at 6' }, { cite },
        ])
      })

      it('still refuses markup in a cite', async () => {
        const { status, body } = await post('/mcp', toolCall('pipeshub_show_citations', {
          citations: [{ cite: '<script>alert(1)</script>', quote: slack }],
        }))

        expect(status).to.equal(400)
        expect(body.error.message).to.include('"params.arguments.citations[0].cite"')
      })

      it('still refuses markup in any other field of the call', async () => {
        const { status, body } = await post('/mcp', toolCall('pipeshub_show_citations', {
          citations: [{ cite, quote: slack, note: '<b>x</b>' }],
        }))

        expect(status).to.equal(400)
        expect(body.error.message).to.include('"params.arguments.citations[0].note"')
      })

      it('still refuses a quote over 100,000 characters as too long', async () => {
        const { status, body } = await post('/mcp', toolCall('pipeshub_show_citations', {
          citations: [{ cite, quote: 'x'.repeat(100_001) }],
        }))

        expect(status).to.equal(400)
        expect(body.error.message).to.include('too long')
        expect(body.error.message).to.include('more than 100,000 characters')
        // A long quote holds no markup: the refusal does not say it was checked for some.
        expect(body.error.message).not.to.include('HTML')
      })

      it('still checks a quote on any other tool', async () => {
        const { status } = await post('/mcp', toolCall('pipeshub_get_record_content', {
          citations: [{ cite, quote: '<!here>' }],
        }))

        expect(status).to.equal(400)
      })
    })
  })
})

describe('XSS Sanitization Middleware: prototype keys', () => {
  // express.json (JSON.parse) gives `__proto__` as an own key; copying it with `sanitized[key] = ...`
  // would set the rebuilt object's prototype and hand the request's properties to later readers.
  const run = (body: unknown, path = '/api/v1/toolsets/instances') => {
    const req = createMockRequest({ path, method: 'POST', body })
    const next = sinon.stub()
    xssSanitizationMiddleware(req, createMockResponse(), next)
    expect(next.calledOnceWithExactly(), 'next was called with an error').to.equal(true)
    return req.body
  }
  const proto = '{"a":1,"__proto__":{"authConfig":{"clientId":"x"}},"b":"two"}'

  it('drops an own __proto__ key instead of making it the prototype', () => {
    const body = run(JSON.parse(proto))
    expect(Object.getPrototypeOf(body)).to.equal(Object.prototype)
    expect(Object.keys(body)).to.deep.equal(['a', 'b'])
    expect(body.authConfig).to.equal(undefined)
    expect(({} as any).authConfig).to.equal(undefined)
  })

  it('drops constructor and prototype keys at every depth', () => {
    const body = run(JSON.parse(
      '{"constructor":{"x":1},"prototype":{"y":2},"keep":{"constructor":"c","prototype":[1],"deep":{"__proto__":{"z":3},"ok":"v"}}}',
    ))
    expect(Object.keys(body)).to.deep.equal(['keep'])
    expect(Object.keys(body.keep)).to.deep.equal(['deep'])
    expect(Object.keys(body.keep.deep)).to.deep.equal(['ok'])
    expect(body.keep.deep.z).to.equal(undefined)
  })

  it('drops them inside arrays and keeps the elements and their order', () => {
    const body = run(JSON.parse(`{"list":[{"__proto__":{"p":1},"n":1},"s",[{"constructor":"c","m":2}],null]}`))
    expect(body.list).to.have.length(4)
    expect(Object.keys(body.list[0])).to.deep.equal(['n'])
    expect(Object.getPrototypeOf(body.list[0])).to.equal(Object.prototype)
    expect(body.list[0].p).to.equal(undefined)
    expect(body.list[1]).to.equal('s')
    expect(Object.keys(body.list[2][0])).to.deep.equal(['m'])
    expect(body.list[3]).to.equal(null)
  })

  it('leaves the rebuilt objects ordinary objects, so consumers can still call Object.prototype methods', () => {
    const body = run(JSON.parse('{"a":{"b":"c"}}'))
    /* eslint-disable no-prototype-builtins -- calling the inherited method is what this test checks */
    expect(body.hasOwnProperty('a')).to.equal(true)
    expect(body.a.hasOwnProperty('b')).to.equal(true)
    /* eslint-enable no-prototype-builtins */
    expect(String(body)).to.equal('[object Object]')
  })

  it('does the same for query and params', () => {
    const req = createMockRequest({
      path: '/api/v1/x', method: 'GET', body: {},
      query: JSON.parse('{"q":"1","__proto__":{"admin":"yes"}}'),
      params: JSON.parse('{"id":"1","constructor":"c"}'),
    })
    const next = sinon.stub()
    xssSanitizationMiddleware(req, createMockResponse(), next)
    expect(Object.keys(req.query)).to.deep.equal(['q'])
    expect((req.query as any).admin).to.equal(undefined)
    expect(Object.keys(req.params)).to.deep.equal(['id'])
  })
})

describe('xssSanitizationMiddleware - names of teams, collections, folders and files', () => {
  const NAMES: [string, string][] = [
    ['/api/v1/teams', 'name'],
    ['/api/v1/teams/team-1', 'name'],
    ['/api/v1/knowledgeBase', 'kbName'],
    ['/api/v1/knowledgeBase/kb-1/folder', 'folderName'],
    ['/api/v1/knowledgeBase/record/r-1', 'recordName'],
  ]
  const send = (path: string, field: string, value: unknown, part = 'body') => {
    const req = createMockRequest({ path, method: part === 'body' ? 'POST' : 'GET', [part]: { [field]: value } })
    const next = sinon.stub()
    xssSanitizationMiddleware(req, createMockResponse(), next)
    return { stored: req[part][field], error: next.firstCall.args[0] }
  }

  for (const [path, field] of NAMES) {
    it(`keeps > as typed in ${field} of ${path}`, () => {
      expect(send(path, field, ' Sales > EMEA & "R" ').stored).to.equal('Sales > EMEA & "R"')
      expect(send(path, 'search', 'Sales > E', 'query').stored).to.equal('Sales > E')
    })

    it(`lets no markup through in ${field} of ${path}`, () => {
      const hostile = [
        '<script>alert(1)</script>', '<img src=x onerror=alert(1)>', '"><svg onload=alert(1)>', '--><b>x</b>',
        '<img src=x onerror=alert(1)//', '< script >alert(1)</ script >', '<<b>>', 'a > b <i', '<!-- x -->', '<',
        '></title><script', '&lt;script&gt;alert(1)&lt;/script&gt;', '\u0000<b\u0000>', '<a\n href=x>', '<?x?>', '<![CDATA[x]]>',
      ]
      for (const value of hostile) {
        const { stored, error } = send(path, field, value)
        // Refused outright, or stored with nothing that can open a tag.
        if (error === undefined) expect(stored, value).to.not.include('<')
        else expect(error, value).to.be.instanceOf(BadRequestError)
      }
    })
  }

  for (const [path, field] of NAMES) {
    it(`keeps a < that cannot open a tag as typed in ${field} of ${path}`, () => {
      for (const name of ['Orders < 50', 'Orders <50', 'c > a < b', 'I <3 docs', 'x <= y', 'a << b']) {
        expect(send(path, field, ` ${name} `).stored).to.equal(name)
        expect(send(path, 'search', name, 'query').stored).to.equal(name)
      }
    })
  }

  it('leaves a name to the sanitizer, whole, when one < in it could open a tag', () => {
    for (const name of ['a < b <i', 'a < b </i', 'a < b <!--', 'a < b <?x', 'a < b <\tb', 'a < b <\u0000b', 'a <<b', 'a <']) {
      expect(send('/api/v1/teams', 'name', name).stored, name).to.not.include('<')
    }
  })

  it('still refuses a name with a tag beside a harmless <', () => {
    expect(send('/api/v1/teams', 'name', 'a < b <i>').error).to.be.instanceOf(BadRequestError)
    expect(send('/api/v1/teams', 'name', '< script >x').error).to.be.instanceOf(BadRequestError)
  })

  // `<` before a digit or `=`, with or without spaces, is text to every parser, also with a `>` later on.
  const COMPARISONS = ['x <5 & y> 3', 'x < 5 & y > 3', 'x <= y and y >= z', '<5>', 'a > b <5 c> d', 'p <  5 or q <= 2 > r', 'one<=two', 'one <= 5 > 3']

  for (const [path, field] of NAMES) {
    it(`keeps a comparison with both < and > as typed in ${field} of ${path}`, () => {
      for (const name of COMPARISONS) {
        expect(send(path, field, ` ${name} `), name).to.deep.equal({ stored: name, error: undefined })
        expect(send(path, 'search', name, 'query'), name).to.deep.equal({ stored: name, error: undefined })
      }
    })

    it(`refuses a comparison that holds, or could become, markup in ${field} of ${path}`, () => {
      const hostile = [
        'x <5 & y> <b>', 'x <5 & y> 3 <b', '<5 <ScRiPt>alert(1)</sCrIpT>', '<5> <!-- x -->', '<5> </b>', '<5> <?x?>', '<5> <!DOCTYPE x>',
        // Taking the `<5>` out leaves a tag behind.
        '<<5>script>alert(1)</script>', '< <5>script>', '<<5>b>', '<<5>/script>',
        // Whitespace and control characters before a tag's name.
        'a < b > c', '<\t5>', '<\n5>', '<\u00005>', '<5> <\tb>', '<5> <\u0000b>', '<\u00a05>', '<\u200b5>', '<\uff15>',
        // Nothing but < and > is loosened.
        '<5 onclick=alert(1)>', '<5> ONERROR =alert(1)', '<5> javascript:alert(1)', '<5> data:text/html,x',
        '<5> &lt;script&gt;', '<5> &#60;script', '<5> &#x3C;script', '<5> %3Cscript%3E',
        `<5> ${' '.repeat(20000)}<b>`, `<5>${'<'.repeat(50000)}`, `<5>${'x'.repeat(10000)} javascript:alert(1)`,
        // Lowercasing makes this letter two characters long, which moves the rest past the checked part.
        `<5>${'\u0130'.repeat(5000)} javascript:alert(1)`,
      ]
      for (const name of hostile) {
        expect(send(path, field, name).error, name.slice(0, 60)).to.be.instanceOf(BadRequestError)
        expect(send(path, 'search', name, 'query').error, name.slice(0, 60)).to.be.instanceOf(BadRequestError)
      }
    })
  }

  it('refuses a comparison with both < and > everywhere else, as before', () => {
    expect(send('/api/v1/teams', 'description', 'x <5 & y> 3').error).to.be.instanceOf(BadRequestError)
    expect(send('/api/v1/org', 'name', 'x <5 & y> 3').error).to.be.instanceOf(BadRequestError)
    expect(send('/api/v1/teams', 'name', { nested: 'x <5 & y> 3' }).error).to.be.instanceOf(BadRequestError)
  })

  it('changes no other field and no other route: a password must reach its check as it was stored', () => {
    expect(send('/api/v1/teams', 'description', 'a > b').stored).to.equal('a &gt; b')
    expect(send('/api/v1/userAccount/authenticate', 'name', 'a > b').stored).to.equal('a &gt; b')
    expect(send('/api/v1/teamsters', 'name', 'a > b').stored).to.equal('a &gt; b')
  })

  it('is not led by an inherited or a non-text name', () => {
    expect(send('/api/v1/teams', 'name', { nested: 'a > b' }).stored).to.deep.equal({ nested: 'a &gt; b' })
    const req = createMockRequest({ path: '/api/v1/teams', method: 'POST', body: JSON.parse('{"__proto__":{"name":"a > b"}}') })
    xssSanitizationMiddleware(req, createMockResponse(), sinon.stub())
    expect(req.body.name).to.equal(undefined)
  })
})
