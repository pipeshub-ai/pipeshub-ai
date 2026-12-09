import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import {
  ConnectorServiceCommand,
  ConnectorServiceCommandOptions,
} from '../../../../src/libs/commands/connector_service/connector.service.command'
import { HttpMethod } from '../../../../src/libs/enums/http-methods.enum'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'

describe('ConnectorServiceCommand', () => {
  beforeEach(() => registerUpstreams({ connector: ['http://connector.local'] }))
  afterEach(() => registerUpstreams({}))

  let fetchStub: sinon.SinonStub

  beforeEach(() => {
    fetchStub = sinon.stub(global, 'fetch')
  })

  afterEach(() => {
    sinon.restore()
  })

  function makeFetchResponse(
    status: number,
    body: any,
    statusText = 'OK',
    headers: Record<string, string> = {},
  ): Response {
    const headersObj = new Headers(headers)
    return {
      ok: status >= 200 && status < 300,
      status,
      statusText,
      headers: headersObj,
      json: sinon.stub().resolves(body),
      text: sinon.stub().resolves(JSON.stringify(body)),
      body: null,
    } as unknown as Response
  }

  it('sends the record content-open header on the outbound request', async () => {
    fetchStub.resolves(makeFetchResponse(200, {}))
    await new ConnectorServiceCommand({
      uri: 'http://connector.local/api/v1/records/r1',
      method: HttpMethod.GET,
      headers: { authorization: 'Bearer t', 'X-Record-Content-Open': '1' },
    }).execute()
    const sent = new Headers(fetchStub.firstCall.args[1].headers as Record<string, string>)
    expect(sent.get('x-record-content-open')).to.equal('1')
  })

  describe('constructor', () => {
    it('should set method, body, and sanitized headers', () => {
      const options: ConnectorServiceCommandOptions = {
        uri: 'http://connector.local/api',
        method: HttpMethod.POST,
        headers: { authorization: 'Bearer token' },
        body: { key: 'value' },
      }
      const cmd = new ConnectorServiceCommand(options)
      // The command should be constructable without error
      expect(cmd).to.be.instanceOf(ConnectorServiceCommand)
    })

    it('should default headers to empty object when not provided', () => {
      const cmd = new ConnectorServiceCommand({
        uri: 'http://connector.local/api',
        method: HttpMethod.GET,
      })
      expect(cmd).to.be.instanceOf(ConnectorServiceCommand)
    })
  })

  describe('execute', () => {
    it('returns no data for a 204 instead of failing to parse the empty body', async () => {
      const response = makeFetchResponse(204, undefined, 'No Content')
      ;(response.json as sinon.SinonStub).rejects(new SyntaxError('Unexpected end of JSON input'))
      fetchStub.resolves(response)

      const result = await new ConnectorServiceCommand({
        uri: 'http://connector.local/api/v1/artifacts/a-1',
        method: HttpMethod.DELETE,
      }).execute()

      expect(result.statusCode).to.equal(204)
      expect(result.data).to.equal(undefined)
      expect((response.json as sinon.SinonStub).called).to.equal(false)
    })

    it('should make a fetch call and return structured response on success', async () => {
      const responseData = { result: 'ok' }
      fetchStub.resolves(
        makeFetchResponse(200, responseData, 'OK', {
          'x-request-id': '123',
        }),
      )

      const cmd = new ConnectorServiceCommand({
        uri: 'http://connector.local/api/data',
        method: HttpMethod.GET,
      })

      const result = await cmd.execute()
      expect(result.statusCode).to.equal(200)
      expect(result.data).to.deep.equal(responseData)
      expect(result.msg).to.equal('OK')
      expect(result.headers).to.have.property('x-request-id', '123')
      expect(fetchStub.calledOnce).to.be.true
    })

    it('sends a timeout signal when one is set', async () => {
      fetchStub.resolves(makeFetchResponse(200, {}))

      await new ConnectorServiceCommand({
        uri: 'http://connector.local/api/data',
        method: HttpMethod.GET,
        timeoutMs: 1000,
      }).execute()

      expect(fetchStub.firstCall.args[1].signal).to.be.instanceOf(AbortSignal)
    })

    it('never resends a request that timed out', async () => {
      fetchStub.rejects(new DOMException('The operation was aborted due to timeout', 'TimeoutError'))

      const cmd = new ConnectorServiceCommand({
        uri: 'http://connector.local/api/data',
        method: HttpMethod.GET,
        timeoutMs: 1000,
      })

      let caught: unknown
      try {
        await cmd.execute()
      } catch (error) {
        caught = error
      }
      expect((caught as Error).name).to.equal('TimeoutError')
      expect(fetchStub.calledOnce).to.be.true
    })

    it('sends a request marked for one attempt only once', async () => {
      fetchStub.rejects(new TypeError('fetch failed'))

      const cmd = new ConnectorServiceCommand({
        uri: 'http://connector.local/api/data',
        method: HttpMethod.POST,
        body: { a: 1 },
        retries: 1,
      })

      let caught: unknown
      try {
        await cmd.execute()
      } catch (error) {
        caught = error
      }
      expect(caught).to.be.instanceOf(TypeError)
      expect(fetchStub.calledOnce).to.be.true
    })

    it('should include query parameters in the URL', async () => {
      fetchStub.resolves(makeFetchResponse(200, {}))

      const cmd = new ConnectorServiceCommand({
        uri: 'http://connector.local/api/search',
        method: HttpMethod.GET,
        queryParams: { q: 'test', page: 1 },
      })

      await cmd.execute()
      const calledUrl = fetchStub.firstCall.args[0]
      expect(calledUrl).to.include('q=test')
      expect(calledUrl).to.include('page=1')
    })

    it('should include body in the request for POST method', async () => {
      fetchStub.resolves(makeFetchResponse(201, { id: '1' }, 'Created'))

      const cmd = new ConnectorServiceCommand({
        uri: 'http://connector.local/api/data',
        method: HttpMethod.POST,
        body: { name: 'test' },
      })

      const result = await cmd.execute()
      expect(result.statusCode).to.equal(201)
      const requestOptions = fetchStub.firstCall.args[1]
      expect(requestOptions.method).to.equal('POST')
      expect(requestOptions.body).to.equal(JSON.stringify({ name: 'test' }))
    })

    it('should sanitize headers and remove disallowed ones', async () => {
      fetchStub.resolves(makeFetchResponse(200, {}))

      const cmd = new ConnectorServiceCommand({
        uri: 'http://connector.local/api/data',
        method: HttpMethod.GET,
        headers: {
          authorization: 'Bearer tok',
          'x-custom-bad': 'should-be-removed',
          'content-type': 'application/json',
        },
      })

      await cmd.execute()
      const requestOptions = fetchStub.firstCall.args[1]
      const headers = requestOptions.headers as Record<string, string>
      expect(headers).to.have.property('authorization')
      expect(headers).to.have.property('content-type')
      expect(headers).not.to.have.property('x-custom-bad')
    })

    it('should retry on fetch failure and succeed on subsequent attempt', async () => {
      fetchStub.onFirstCall().rejects(new Error('network error'))
      fetchStub.onSecondCall().resolves(makeFetchResponse(200, { ok: true }))

      const cmd = new ConnectorServiceCommand({
        uri: 'http://connector.local/api/data',
        method: HttpMethod.GET,
      })

      const result = await cmd.execute()
      expect(result.statusCode).to.equal(200)
      expect(fetchStub.calledTwice).to.be.true
    })

    it('should throw after exhausting retries', async () => {
      fetchStub.rejects(new Error('persistent failure'))

      const cmd = new ConnectorServiceCommand({
        uri: 'http://connector.local/api/data',
        method: HttpMethod.GET,
      })

      try {
        await cmd.execute()
        expect.fail('Should have thrown')
      } catch (err: any) {
        expect(err.message).to.equal('persistent failure')
      }
    })

    it('should handle non-200 status codes without throwing', async () => {
      fetchStub.resolves(
        makeFetchResponse(404, { error: 'not found' }, 'Not Found'),
      )

      const cmd = new ConnectorServiceCommand({
        uri: 'http://connector.local/api/missing',
        method: HttpMethod.GET,
      })

      const result = await cmd.execute()
      expect(result.statusCode).to.equal(404)
      expect(result.msg).to.equal('Not Found')
    })

    it('should convert response headers to a plain object', async () => {
      fetchStub.resolves(
        makeFetchResponse(200, {}, 'OK', {
          'content-type': 'application/json',
          'x-ratelimit-remaining': '99',
        }),
      )

      const cmd = new ConnectorServiceCommand({
        uri: 'http://connector.local/api/data',
        method: HttpMethod.GET,
      })

      const result = await cmd.execute()
      expect(result.headers).to.deep.include({
        'content-type': 'application/json',
        'x-ratelimit-remaining': '99',
      })
    })
  })
})
