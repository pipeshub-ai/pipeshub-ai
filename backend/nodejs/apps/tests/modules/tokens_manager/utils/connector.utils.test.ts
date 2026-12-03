import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { Response } from 'express'
import {
  handleBackendError,
  retryAfterToSeconds,
  handleConnectorResponse,
  fetchConnectorInstanceSummary,
  annotateLocalFsDesktopPresence,
  respondLocalFsDesktopRefusal,
  localFsRefusalFromBackend,
  DESKTOP_OFFLINE_CODE,
  DESKTOP_OWNED_BY_OTHER_DEVICE_CODE,
  DESKTOP_UNCLAIMED_CODE,
} from '../../../../src/modules/tokens_manager/utils/connector.utils'
import {
  BadRequestError,
  UnauthorizedError,
  ForbiddenError,
  NotFoundError,
  ConflictError,
  BadGatewayError,
  InternalServerError,
  ServiceUnavailableError,
  GatewayTimeoutError,
  TooManyRequestsError,
  UnprocessableEntityError,
} from '../../../../src/libs/errors/http.errors'

describe('tokens_manager/utils/connector.utils', () => {
  afterEach(() => {
    sinon.restore()
  })

  describe('handleBackendError', () => {
    it('should return ServiceUnavailableError for ECONNREFUSED', () => {
      const error = { cause: { code: 'ECONNREFUSED' } }
      const result = handleBackendError(error, 'test operation')
      expect(result).to.be.instanceOf(ServiceUnavailableError)
    })

    it('should return ServiceUnavailableError for fetch failed message', () => {
      const error = { message: 'fetch failed' }
      const result = handleBackendError(error, 'test operation')
      expect(result).to.be.instanceOf(ServiceUnavailableError)
    })

    it('should return BadRequestError for status 400', () => {
      const error = { statusCode: 400, data: { detail: 'bad input' }, message: '' }
      const result = handleBackendError(error, 'test operation')
      expect(result).to.be.instanceOf(BadRequestError)
    })

    it('should return UnauthorizedError for status 401', () => {
      const error = { statusCode: 401, data: { detail: 'unauthorized' }, message: '' }
      const result = handleBackendError(error, 'test operation')
      expect(result).to.be.instanceOf(UnauthorizedError)
    })

    it('should return ForbiddenError for status 403', () => {
      const error = { statusCode: 403, data: { detail: 'forbidden' }, message: '' }
      const result = handleBackendError(error, 'test operation')
      expect(result).to.be.instanceOf(ForbiddenError)
    })

    it('should return NotFoundError for status 404', () => {
      const error = { statusCode: 404, data: { detail: 'not found' }, message: '' }
      const result = handleBackendError(error, 'test operation')
      expect(result).to.be.instanceOf(NotFoundError)
    })

    it('should return ConflictError for status 409', () => {
      const error = { statusCode: 409, data: { detail: 'conflict' }, message: '' }
      const result = handleBackendError(error, 'test operation')
      expect(result).to.be.instanceOf(ConflictError)
    })

    it('should return BadGatewayError for status 500', () => {
      const error = { statusCode: 500, data: { detail: 'server error' }, message: '' }
      const result = handleBackendError(error, 'test operation')
      expect(result).to.be.instanceOf(BadGatewayError)
    })

    it('should keep status 422 as UnprocessableEntityError', () => {
      const error = { statusCode: 422, data: { detail: 'validation error' }, message: '' }
      const result = handleBackendError(error, 'test operation')
      expect(result).to.be.instanceOf(UnprocessableEntityError)
    })

    it('should keep a 503 as ServiceUnavailableError with the upstream Retry-After', () => {
      const error = {
        statusCode: 503,
        data: { detail: "We couldn't confirm your sign-in just now. Please try again in a few seconds." },
        headers: { 'retry-after': '5' },
        message: '',
      }
      const result = handleBackendError(error, 'test operation') as ServiceUnavailableError
      expect(result).to.be.instanceOf(ServiceUnavailableError)
      expect(result.message).to.equal("We couldn't confirm your sign-in just now. Please try again in a few seconds.")
      expect(result.metadata).to.deep.equal({ retryAfter: '5' })
    })

    it('should keep a 503 without Retry-After as ServiceUnavailableError', () => {
      const error = { statusCode: 503, data: { detail: 'busy' }, message: '' }
      const result = handleBackendError(error, 'test operation') as ServiceUnavailableError
      expect(result).to.be.instanceOf(ServiceUnavailableError)
      expect(result.metadata).to.be.undefined
    })

    it('should keep a 504 as GatewayTimeoutError', () => {
      const error = { statusCode: 504, data: { detail: 'timed out' }, message: '' }
      expect(handleBackendError(error, 'test operation')).to.be.instanceOf(GatewayTimeoutError)
    })

    it('should keep a 429 as TooManyRequestsError', () => {
      const error = { statusCode: 429, data: { detail: 'slow down' }, headers: { 'retry-after': '30' }, message: '' }
      const result = handleBackendError(error, 'test operation') as TooManyRequestsError
      expect(result).to.be.instanceOf(TooManyRequestsError)
      expect(result.metadata).to.deep.equal({ retryAfter: '30' })
    })

    it('should give a busy 503 with no detail a plain retry hint, not an axios message', () => {
      const error = { statusCode: 503, data: {}, headers: { 'retry-after': '5' }, message: 'Request failed with status code 503' }
      const result = handleBackendError(error, 'test operation') as ServiceUnavailableError
      expect(result).to.be.instanceOf(ServiceUnavailableError)
      expect(result.message).to.equal(
        'This part of PipesHub is briefly unavailable. Please try again in 5 seconds.',
      )
    })

    it('should give a 429 and a 504 with no detail a plain message', () => {
      const busy = handleBackendError({ statusCode: 429, data: {}, message: '' }, 'test operation')
      expect(busy.message).to.equal(
        'PipesHub is handling a lot of requests right now. Please try again in a few seconds.',
      )
      const slow = handleBackendError({ statusCode: 504, data: undefined, message: '' }, 'test operation')
      expect(slow.message).to.equal(
        'This took longer than expected to respond. Please try again in a few seconds.',
      )
    })

    it('should turn a future HTTP-date Retry-After into the seconds left', () => {
      const inTen = new Date(Date.now() + 9_500).toUTCString()
      const result = handleBackendError(
        { statusCode: 503, data: {}, headers: { 'retry-after': inTen }, message: '' },
        'test operation',
      )
      expect(result.message).to.match(/^This part of PipesHub is briefly unavailable\. Please try again in (9|10) seconds\.$/)
    })

    it('should fall back to "a few seconds" for a past or invalid Retry-After', () => {
      const past = new Date(Date.now() - 60_000).toUTCString()
      for (const header of [past, 'soon', '0', '600']) {
        const result = handleBackendError(
          { statusCode: 503, data: {}, headers: { 'retry-after': header }, message: '' },
          'test operation',
        )
        expect(result.message).to.equal(
          'This part of PipesHub is briefly unavailable. Please try again in a few seconds.',
        )
      }
    })

    it('should parse Retry-After seconds and dates against a fixed clock', () => {
      const now = Date.parse('Wed, 21 Oct 2026 07:28:00 GMT')
      expect(retryAfterToSeconds('7', now)).to.equal(7)
      expect(retryAfterToSeconds('Wed, 21 Oct 2026 07:28:04 GMT', now)).to.equal(4)
      expect(retryAfterToSeconds('Wed, 21 Oct 2026 07:27:00 GMT', now)).to.be.undefined
      expect(retryAfterToSeconds('not a date', now)).to.be.undefined
      expect(retryAfterToSeconds(undefined, now)).to.be.undefined
    })

    it('should forward the credential option: a 401 to a call with a token Node minted is a 502', () => {
      const result = handleBackendError({ statusCode: 401, data: {}, message: '' }, 'test operation', {
        credential: 'service',
      })
      expect(result).to.be.instanceOf(BadGatewayError)
      expect(handleBackendError({ statusCode: 401, data: {}, message: '' }, 'test operation')).to.be.instanceOf(
        UnauthorizedError,
      )
    })

    it('should return an already-mapped HTTP error unchanged', () => {
      const mapped = new ServiceUnavailableError('busy', { retryAfter: '5' })
      expect(handleBackendError(mapped, 'test operation')).to.equal(mapped)
    })

    it('should return InternalServerError for unknown status codes', () => {
      const error = { statusCode: 999, data: { detail: 'unknown' }, message: '' }
      const result = handleBackendError(error, 'test operation')
      expect(result).to.be.instanceOf(InternalServerError)
    })

    it('should return ServiceUnavailableError for ECONNREFUSED in errorDetail', () => {
      const error = { statusCode: 500, data: { detail: 'ECONNREFUSED' }, message: '' }
      expect(handleBackendError(error, 'test operation')).to.be.instanceOf(ServiceUnavailableError)
    })

    it('should use data.reason as fallback error detail', () => {
      const error = { statusCode: 400, data: { reason: 'bad reason' }, message: '' }
      const result = handleBackendError(error, 'test operation')
      expect(result).to.be.instanceOf(BadRequestError)
    })

    it('should stringify FastAPI validation error array (422)', () => {
      const error = {
        statusCode: 422,
        data: {
          detail: [
            { loc: ['body', 'field1'], msg: 'Field is required', type: 'value_error.missing' },
            { loc: ['body', 'field2'], msg: 'Invalid type', type: 'type_error.integer' },
          ],
        },
        message: '',
      }
      const result = handleBackendError(error, 'test operation')
      expect(result).to.be.instanceOf(UnprocessableEntityError)
      expect(result.message).to.include('Field is required')
      expect(result.message).to.include('Invalid type')
    })

    it('should handle detail as array of objects without msg property', () => {
      const error = {
        statusCode: 422,
        data: {
          detail: [
            { loc: ['body', 'field1'], type: 'value_error' },
            { something: 'else' },
          ],
        },
        message: '',
      }
      const result = handleBackendError(error, 'test operation')
      expect(result).to.be.instanceOf(UnprocessableEntityError)
      // Should stringify the objects
      expect(result.message).to.be.a('string')
    })

    it('should handle detail as object', () => {
      const error = {
        statusCode: 400,
        data: { detail: { error: 'complex error', code: 123 } },
        message: '',
      }
      const result = handleBackendError(error, 'test operation')
      expect(result).to.be.instanceOf(BadRequestError)
      expect(result.message).to.include('error')
      expect(result.message).to.include('complex error')
    })

    it('should handle detail as primitive string', () => {
      const error = { statusCode: 400, data: { detail: 'simple string error' }, message: '' }
      const result = handleBackendError(error, 'test operation')
      expect(result).to.be.instanceOf(BadRequestError)
      expect(result.message).to.equal('simple string error')
    })

    it('should handle missing detail gracefully', () => {
      const error = { statusCode: 400, data: {}, message: 'fallback message' }
      const result = handleBackendError(error, 'test operation')
      expect(result).to.be.instanceOf(BadRequestError)
      expect(result.message).to.equal('fallback message')
    })

    it('should default to the standard reason phrase when all detail sources are missing', () => {
      const error = { statusCode: 400, data: {}, message: '' }
      const result = handleBackendError(error, 'test operation')
      expect(result).to.be.instanceOf(BadRequestError)
      expect(result.message).to.equal('Bad Request')
    })
  })

  describe('handleConnectorResponse', () => {
    it('should return success response with data', () => {
      const res: any = {
        status: sinon.stub().returnsThis(),
        json: sinon.stub(),
      }
      const connectorResponse = { statusCode: 200, data: { foo: 'bar' } }

      handleConnectorResponse(connectorResponse, res, 'Test op', 'Not found')

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.calledWith({ foo: 'bar' })).to.be.true
    })

    it('should throw when status code is not 2xx', () => {
      const res: any = { status: sinon.stub().returnsThis(), json: sinon.stub() }
      const connectorResponse = { statusCode: 404, data: { detail: 'not found' } }

      expect(() =>
        handleConnectorResponse(connectorResponse, res, 'Test op', 'Not found'),
      ).to.throw()
    })

    it('should throw NotFoundError when data is missing', () => {
      const res: any = { status: sinon.stub().returnsThis(), json: sinon.stub() }
      const connectorResponse = { statusCode: 200, data: null }

      expect(() =>
        handleConnectorResponse(connectorResponse, res, 'Test op', 'Not found'),
      ).to.throw(NotFoundError, 'Test op failed: Not found')
    })

    it('throws NotFoundError when a 200 has no body at all', () => {
      const res: any = { status: sinon.stub().returnsThis(), json: sinon.stub() }

      expect(() =>
        handleConnectorResponse({ statusCode: 200, data: undefined }, res, 'Test op', 'Not found'),
      ).to.throw(NotFoundError)
    })

    it('relays a 204 as an empty 204, not "not found"', () => {
      const res: any = { status: sinon.stub().returnsThis(), json: sinon.stub(), end: sinon.stub() }

      handleConnectorResponse({ statusCode: 204, data: undefined }, res, 'Test op', 'Not found')

      expect(res.status.calledOnceWithExactly(204)).to.be.true
      expect(res.end.calledOnce).to.be.true
      expect(res.json.called).to.be.false
    })

    for (const answer of [false, 0, '']) {
      it(`relays a 200 whose JSON is ${JSON.stringify(answer)} as it is, not "not found"`, () => {
        const res: any = { status: sinon.stub().returnsThis(), json: sinon.stub() }

        handleConnectorResponse({ statusCode: 200, data: answer }, res, 'Test op', 'Not found')

        expect(res.status.calledOnceWithExactly(200)).to.be.true
        expect(res.json.calledOnceWithExactly(answer)).to.be.true
      })
    }
  })

  describe('fetchConnectorInstanceSummary', () => {
    const appConfig: any = { connectorBackend: 'http://connectors.test' }
    const connector = { _key: 'conn 1', type: 'Web', scope: 'team', createdBy: 'user-1' }

    const withConnector = { success: true, connector }

    const readAnswers = (statusCode: number, data: unknown) => {
      const connectorUtils = require('../../../../src/modules/tokens_manager/utils/connector.utils')
      return sinon.stub(connectorUtils, 'executeConnectorCommand').resolves({ statusCode, data })
    }

    const failure = async (): Promise<Error> => {
      try {
        await fetchConnectorInstanceSummary('conn 1', appConfig, { authorization: 'Bearer t' })
      } catch (error) {
        return error as Error
      }
      throw new Error('expected the read to throw')
    }

    for (const statusCode of [200, 201, 299]) {
      it(`returns the connector for a ${statusCode}`, async () => {
        const call = readAnswers(statusCode, withConnector)
        const result = await fetchConnectorInstanceSummary('conn 1', appConfig, { authorization: 'Bearer t' })
        expect(result).to.deep.equal(connector)
        expect(call.firstCall.args.slice(0, 3)).to.deep.equal([
          'http://connectors.test/api/v1/connectors/conn%201',
          'GET',
          { authorization: 'Bearer t' },
        ])
      })
    }

    for (const statusCode of [199, 300]) {
      it(`throws a 500 that names the read for a ${statusCode}, even with a connector`, async () => {
        readAnswers(statusCode, withConnector)
        const error = await failure()
        expect(error).to.be.instanceOf(InternalServerError)
        expect(error.message).to.include('tried to load this connector')
      })
    }

    it("keeps the service's 404 and its words", async () => {
      readAnswers(404, { detail: 'This connector was not found.' })
      const error = await failure()
      expect(error).to.be.instanceOf(NotFoundError)
      expect(error.message).to.equal('This connector was not found.')
    })

    it('keeps a 503', async () => {
      readAnswers(503, { detail: 'starting up' })
      expect(await failure()).to.be.instanceOf(ServiceUnavailableError)
    })

    it('answers a 5xx with a 502 that names the read', async () => {
      readAnswers(500, { detail: 'arangodb: connection refused' })
      const error = await failure()
      expect(error).to.be.instanceOf(BadGatewayError)
      expect(error.message).to.include('tried to load this connector')
      expect(error.message).to.not.include('arangodb')
    })

    for (const [what, statusCode, data] of [
      ['a 200 without the connector', 200, { success: true }],
      ['a 204 with no body', 204, undefined],
      ['a 200 with a JSON null body', 200, null],
    ] as const) {
      it(`throws a 500 "Failed to fetch connector state" for ${what}`, async () => {
        readAnswers(statusCode, data)
        const error = await failure()
        expect(error).to.be.instanceOf(InternalServerError)
        expect((error as InternalServerError).code).to.equal('HTTP_INTERNAL_SERVER_ERROR')
        expect(error.message).to.equal('Failed to fetch connector state')
      })
    }
  })
})

describe('tokens_manager/utils/connector.utils - Local FS desktop presence', () => {
  describe('annotateLocalFsDesktopPresence', () => {
    const presence = () => ({
      isLocalFsDeviceOnline: sinon.stub(),
      isDesktopConnected: sinon.stub().returns(null),
    })
    const localFs = (overrides: Record<string, unknown> = {}) => ({
      _key: 'c1',
      type: 'Local FS',
      createdBy: 'owner-1',
      isActive: true,
      ownerDeviceId: 'dev-a',
      ...overrides,
    })

    it('stamps desktopOnline from the owner device, keyed by createdBy', () => {
      const p = presence()
      p.isLocalFsDeviceOnline.returns(false)
      const body = { success: true, connector: localFs() }

      annotateLocalFsDesktopPresence(body, 'org-1', p)

      expect(body.connector).to.have.property('desktopOnline', false)
      expect(p.isLocalFsDeviceOnline.calledOnceWithExactly('org-1', 'owner-1', 'dev-a')).to.be.true
    })

    it('stamps only the Local FS rows of a list, each by its own owner device', () => {
      const p = presence()
      p.isLocalFsDeviceOnline.withArgs('org-1', 'owner-1', 'dev-a').returns(true)
      p.isLocalFsDeviceOnline.withArgs('org-1', 'owner-2', 'dev-b').returns(false)
      const body = {
        connectors: [
          localFs(),
          { _key: 'c2', type: 'Slack', createdBy: 'owner-1', isActive: true },
          localFs({ _key: 'c3', type: 'local_fs', createdBy: 'owner-2', ownerDeviceId: 'dev-b' }),
        ],
      }

      annotateLocalFsDesktopPresence(body, 'org-1', p)

      expect(body.connectors[0]).to.have.property('desktopOnline', true)
      expect(body.connectors[1]).to.not.have.property('desktopOnline')
      expect(body.connectors[2]).to.have.property('desktopOnline', false)
      expect(p.isLocalFsDeviceOnline.calledTwice).to.be.true
    })

    it('omits the field when presence is unknown', () => {
      const p = presence()
      p.isLocalFsDeviceOnline.returns(null)
      const body = { connector: localFs() }

      annotateLocalFsDesktopPresence(body, 'org-1', p)

      expect(body.connector).to.not.have.property('desktopOnline')
    })

    it('skips connectors whose sync is not enabled', () => {
      const p = presence()
      p.isLocalFsDeviceOnline.returns(false)
      const body = { connector: localFs({ isActive: false }) }

      annotateLocalFsDesktopPresence(body, 'org-1', p)

      expect(body.connector).to.not.have.property('desktopOnline')
      expect(p.isLocalFsDeviceOnline.called).to.be.false
    })

    it('leaves desktopOnline unset when the connector has no owner device', () => {
      const p = presence()
      p.isLocalFsDeviceOnline.returns(false)
      const body = { connector: localFs({ ownerDeviceId: null }) }

      annotateLocalFsDesktopPresence(body, 'org-1', p)

      expect(body.connector).to.not.have.property('desktopOnline')
      expect(p.isLocalFsDeviceOnline.called).to.be.false
    })

    it('is a no-op without presence, orgId, owner, or a body', () => {
      const p = presence()
      p.isLocalFsDeviceOnline.returns(false)
      const noOwner = { connector: localFs({ createdBy: undefined }) }

      annotateLocalFsDesktopPresence(noOwner, 'org-1', p)
      annotateLocalFsDesktopPresence({ connector: localFs() }, undefined, p)
      annotateLocalFsDesktopPresence({ connector: localFs() }, 'org-1', null)
      annotateLocalFsDesktopPresence(null, 'org-1', p)
      annotateLocalFsDesktopPresence('text', 'org-1', p)

      expect(noOwner.connector).to.not.have.property('desktopOnline')
      expect(p.isLocalFsDeviceOnline.called).to.be.false
    })
  })

  describe('respondLocalFsDesktopRefusal', () => {
    type LocalFsRefusalBody = {
      success: boolean
      code: string
      message: string
      details: { code: string; connectorId: string; ownerDeviceName?: string }
    }

    type LocalFsRefusalResponse = {
      status: sinon.SinonStub<[409], LocalFsRefusalResponse>
      json: sinon.SinonStub<[LocalFsRefusalBody], LocalFsRefusalResponse>
    }

    function createLocalFsRefusalRes(): LocalFsRefusalResponse {
      const res = {
        status: sinon.stub<[409], LocalFsRefusalResponse>(),
        json: sinon.stub<[LocalFsRefusalBody], LocalFsRefusalResponse>(),
      }
      res.status.returns(res)
      res.json.returns(res)
      return res
    }

    it('writes a 409 whose details.code the frontend can match', () => {
      const res = createLocalFsRefusalRes()

      respondLocalFsDesktopRefusal(res as unknown as Response, 'c1')

      expect(res.status.calledOnceWith(409)).to.be.true
      const body = res.json.firstCall.args[0]
      expect(body.success).to.equal(false)
      expect(body.code).to.equal(DESKTOP_OFFLINE_CODE)
      expect(body.details).to.deep.include({ code: DESKTOP_OFFLINE_CODE, connectorId: 'c1' })
      expect(body.message).to.be.a('string').and.not.empty
    })

    it('uses the unclaimed code and first-enable wording for that reason', () => {
      const res = createLocalFsRefusalRes()

      respondLocalFsDesktopRefusal(res as unknown as Response, 'c1', 'unclaimed')

      expect(res.status.calledOnceWith(409)).to.be.true
      const body = res.json.firstCall.args[0]
      expect(body.code).to.equal(DESKTOP_UNCLAIMED_CODE)
      expect(body.details.code).to.equal(DESKTOP_UNCLAIMED_CODE)
      expect(body.message).to.include('enable sync there once')
    })

    it('names the owner device when refusing another device', () => {
      const res = createLocalFsRefusalRes()

      respondLocalFsDesktopRefusal(res as unknown as Response, 'c1', 'other_device', 'Work Laptop')

      const body = res.json.firstCall.args[0]
      expect(body.code).to.equal(DESKTOP_OWNED_BY_OTHER_DEVICE_CODE)
      expect(body.details).to.deep.include({
        code: DESKTOP_OWNED_BY_OTHER_DEVICE_CODE,
        connectorId: 'c1',
        ownerDeviceName: 'Work Laptop',
      })
      expect(body.message).to.include('Work Laptop')
    })
  })

  describe('localFsRefusalFromBackend', () => {
    it('maps a Python 409 whose detail leads with a refusal code', () => {
      expect(
        localFsRefusalFromBackend({
          statusCode: 409,
          data: { detail: 'DESKTOP_OWNED_BY_OTHER_DEVICE: Connector c1 is owned by device X.' },
        }),
      ).to.equal('other_device')
      expect(
        localFsRefusalFromBackend({ statusCode: 409, data: { detail: 'DESKTOP_UNCLAIMED: no owner' } }),
      ).to.equal('unclaimed')
    })

    it('reads the code off an object-shaped detail', () => {
      expect(
        localFsRefusalFromBackend({ statusCode: 409, data: { detail: { code: 'DESKTOP_OFFLINE' } } }),
      ).to.equal('offline')
      expect(
        localFsRefusalFromBackend({ statusCode: 409, data: { detail: { code: 'HTTP_CONFLICT' } } }),
      ).to.equal(null)
      // A non-string `code` must not be coerced into a lookup.
      expect(
        localFsRefusalFromBackend({ statusCode: 409, data: { detail: { code: 42 } } }),
      ).to.equal(null)
      expect(localFsRefusalFromBackend({ statusCode: 409, data: { detail: {} } })).to.equal(null)
    })

    it('does not resolve inherited object keys to a reason', () => {
      // respondLocalFsDesktopRefusal indexes DESKTOP_REFUSAL by the reason, so
      // anything but a real reason here throws on an otherwise ordinary 409.
      expect(
        localFsRefusalFromBackend({ statusCode: 409, data: { detail: 'constructor: boom' } }),
      ).to.equal(null)
      expect(
        localFsRefusalFromBackend({ statusCode: 409, data: { detail: { code: 'toString' } } }),
      ).to.equal(null)
    })

    it('ignores other conflicts and non-409 responses', () => {
      expect(
        localFsRefusalFromBackend({
          statusCode: 409,
          data: { detail: 'A full sync is in progress. Please wait and try again.' },
        }),
      ).to.equal(null)
      expect(
        localFsRefusalFromBackend({ statusCode: 400, data: { detail: 'DESKTOP_UNCLAIMED: no owner' } }),
      ).to.equal(null)
      expect(localFsRefusalFromBackend({ statusCode: 200, data: {} })).to.equal(null)
    })
  })
})
