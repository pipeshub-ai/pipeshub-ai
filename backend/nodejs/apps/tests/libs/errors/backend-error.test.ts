import { expect } from 'chai'
import sinon from 'sinon'
import { DatabaseError } from 'pg'
import {
  handleBackendError,
  KB_BEING_DELETED_MESSAGE,
  SERVICE_UNAVAILABLE_MESSAGE,
  unansweredCallError,
  unansweredKind,
} from '../../../src/libs/errors/backend-error'
import { Logger } from '../../../src/libs/services/logger.service'
import { logLevelFor } from '../../../src/libs/utils/error.middleware.utils'
import { classifyRequestError } from '../../../src/libs/utils/error-class'
import {
  BadGatewayError,
  BadRequestError,
  ConflictError,
  ForbiddenError,
  GatewayTimeoutError,
  GoneError,
  InternalServerError,
  LargePayloadError,
  NotFoundError,
  NotImplementedError,
  PaymentRequiredError,
  ServiceUnavailableError,
  TooManyRequestsError,
  UnauthorizedError,
  UnprocessableEntityError,
} from '../../../src/libs/errors/http.errors'
import { BaseError } from '../../../src/libs/errors/base.error'
import { isClientSafeError, serverFailureMessage } from '../../../src/libs/errors/reader-friendly'

describe('handleBackendError', () => {
  describe('a 4xx keeps the service\'s own words', () => {
    it('passes a 400 through', () => {
      const result = handleBackendError(
        { statusCode: 400, data: { detail: 'Pick at least one folder to sync.' } },
        'create connector',
      )
      expect(result).to.be.instanceOf(BadRequestError)
      expect(result.message).to.equal('Pick at least one folder to sync.')
    })

    it('passes a 403 through', () => {
      const result = handleBackendError(
        { statusCode: 403, data: { reason: 'You can only edit collections you own.' } },
        'rename collection',
      )
      expect(result).to.be.instanceOf(ForbiddenError)
      expect(result.message).to.equal('You can only edit collections you own.')
    })

    it('passes a 402 through with only its message', () => {
      const message = 'Payment required by the upstream service'
      const result = handleBackendError(
        { response: { status: 402, data: { detail: { code: 'PAYMENT_REQUIRED', message } } } },
        'Chat Stream',
      )
      expect(result).to.be.instanceOf(PaymentRequiredError)
      expect((result as PaymentRequiredError).statusCode).to.equal(402)
      expect(result.message).to.equal(message)
    })

    it('maps a 402 to a warning for the error middleware, and logs nothing itself', () => {
      const warn = sinon.stub(Logger.prototype, 'warn')
      const error = sinon.stub(Logger.prototype, 'error')
      try {
        const result = handleBackendError(
          {
            response: {
              status: 402,
              data: { detail: { code: 'PAYMENT_REQUIRED', message: 'Payment required by the upstream service' } },
            },
          },
          'Chat Stream',
        )
        expect(logLevelFor(result)).to.equal('warn')
        expect(warn.called).to.equal(false)
        expect(error.called).to.equal(false)
      } finally {
        sinon.restore()
      }
    })

    it('keeps the status of an answer whose message says "fetch failed"', () => {
      const answered = Object.assign(new Error('Payment check: fetch failed'), {
        response: { status: 402, data: { detail: { code: 'PAYMENT_REQUIRED', message: 'Payment check: fetch failed' } } },
      })
      const result = handleBackendError(answered, 'Chat Stream')
      expect(result).to.be.instanceOf(PaymentRequiredError)
      expect(result.message).to.equal('Payment check: fetch failed')
    })

    it('maps any other 4xx it passes on to a warning too', () => {
      const warn = sinon.stub(Logger.prototype, 'warn')
      const error = sinon.stub(Logger.prototype, 'error')
      try {
        const result = handleBackendError(
          { statusCode: 400, data: { detail: 'Pick at least one folder to sync.' } },
          'create connector',
        )
        expect(logLevelFor(result)).to.equal('warn')
        expect(warn.called).to.equal(false)
        expect(error.called).to.equal(false)
      } finally {
        sinon.restore()
      }
    })

    it('reads an axios-shaped 404', () => {
      const result = handleBackendError(
        { response: { status: 404, data: { message: 'That team no longer exists.' } } },
        'get team',
      )
      expect(result).to.be.instanceOf(NotFoundError)
      expect(result.message).to.equal('That team no longer exists.')
    })
  })

  describe("another Node service's error body ({ error: { code, message } })", () => {
    const nodeAnswer = (status: number, error: unknown, extra: Record<string, unknown> = {}) => ({
      response: { status, data: { error, ...extra } },
    })

    it("keeps a 400's sentence", () => {
      const sentence = 'Uploaded file extension .docx does not match the original document extension pdf'
      const result = handleBackendError(nodeAnswer(400, { code: 'HTTP_BAD_REQUEST', message: sentence }), 'save this file')
      expect(result).to.be.instanceOf(BadRequestError)
      expect(result.message).to.equal(sentence)
    })

    it("keeps a 409's sentence", () => {
      const result = handleBackendError(
        nodeAnswer(409, { code: 'HTTP_CONFLICT', message: 'That name is already taken.' }),
        'save this file',
      )
      expect(result).to.be.instanceOf(ConflictError)
      expect(result.message).to.equal('That name is already taken.')
    })

    it("reads it from a service command's answer before the status text the command keeps", () => {
      const result = handleBackendError(
        { statusCode: 400, data: { error: { message: 'This document cannot be versioned' } }, msg: 'Bad Request' },
        'delete the conversation files',
      )
      expect(result.message).to.equal('This document cannot be versioned')
    })

    it('a top-level detail still wins over error.message', () => {
      const result = handleBackendError(
        nodeAnswer(400, { message: 'node words' }, { detail: 'Pick at least one folder to sync.' }),
        'create connector',
      )
      expect(result.message).to.equal('Pick at least one folder to sync.')
    })

    it('a top-level message or reason still wins over error.message', () => {
      for (const key of ['message', 'reason']) {
        const result = handleBackendError(nodeAnswer(400, { message: 'node words' }, { [key]: 'top' }), 'save this file')
        expect(result.message, key).to.equal('top')
      }
    })

    it('a plain-string error is not read as the sentence', () => {
      const result = handleBackendError(nodeAnswer(400, 'invalid_grant'), 'save this file')
      expect(result).to.be.instanceOf(BadRequestError)
      expect(result.message).to.equal('Bad Request')
    })

    it('an error.message that is not a string is ignored', () => {
      const result = handleBackendError(nodeAnswer(400, { message: { text: 'nested' } }), 'save this file')
      expect(result.message).to.equal('Bad Request')
    })

    it("a 5xx still gets our sentence, never the service's words", () => {
      const result = handleBackendError(
        nodeAnswer(500, { code: 'INTERNAL_ERROR', message: 'disk /var/lib/storage full' }),
        'save this file',
      )
      expect(result).to.be.instanceOf(BadGatewayError)
      expect(result.message).to.equal(
        'Something went wrong while PipesHub tried to save this file. Please try again in a moment; if it keeps happening, ask your admin to check the services page.',
      )
    })
  })

  describe('a validation array never reads as "[object Object]"', () => {
    it('joins the messages a FastAPI 422 sends', () => {
      const result = handleBackendError(
        {
          statusCode: 422,
          data: {
            detail: [
              { loc: ['body', 'name'], msg: 'Name is required', type: 'missing' },
              { loc: ['body', 'url'], msg: 'URL must start with https', type: 'value_error' },
            ],
          },
        },
        'create connector',
      )
      expect(result).to.be.instanceOf(UnprocessableEntityError)
      expect(result.message).to.equal('Name is required; URL must start with https')
      expect(result.message).to.not.include('[object Object]')
    })

    it('does the same for the axios shape, which used to render objects', () => {
      const result = handleBackendError(
        {
          response: {
            status: 422,
            data: { detail: [{ msg: 'Name is required' }] },
          },
        },
        'create agent',
      )
      expect(result.message).to.equal('Name is required')
      expect(result.message).to.not.include('[object Object]')
    })
  })

  describe('a 5xx never repeats what the service said', () => {
    it('tells the reader what failed and what to do', () => {
      const result = handleBackendError(
        {
          statusCode: 500,
          data: { detail: "KeyError: 'llm' in qdrant_client.upsert" },
        },
        'create team',
      )
      expect(result).to.be.instanceOf(BadGatewayError)
      expect(result.message).to.equal(
        'Something went wrong while PipesHub tried to create team. Please try again in a moment; if it keeps happening, ask your admin to check the services page.',
      )
      expect(result.message).to.not.include('KeyError')
      expect(result.message).to.not.include('qdrant')
    })

    it('lower-cases a capitalised operation but leaves an initialism alone', () => {
      expect(handleBackendError({ statusCode: 500, data: {} }, 'Get Agent').message).to.include(
        'tried to get Agent',
      )
      expect(handleBackendError({ statusCode: 500, data: {} }, 'AI Model Usage').message).to.include(
        'tried to AI Model Usage',
      )
    })

    it('reads as a sentence when the operation says what was going on', () => {
      expect(handleBackendError({ statusCode: 500, data: {} }, 'Getting knowledge hub nodes').message).to.include(
        'while PipesHub was getting knowledge hub nodes. Please',
      )
    })
  })

  describe('busy or slow', () => {
    it('keeps a 429 retryable and quotes the wait', () => {
      const result = handleBackendError(
        { statusCode: 429, data: {}, headers: { 'retry-after': '5' } },
        'search',
      )
      expect(result).to.be.instanceOf(TooManyRequestsError)
      expect(result.message).to.include('try again in 5 seconds')
    })

    it('takes Retry-After from an axios response, where it actually lives', () => {
      const result = handleBackendError(
        {
          response: {
            status: 503,
            data: {},
            headers: { 'retry-after': '7' },
          },
        },
        'search',
      ) as ServiceUnavailableError
      expect(result).to.be.instanceOf(ServiceUnavailableError)
      expect(result.metadata).to.deep.equal({ retryAfter: '7' })
      expect(result.message).to.include('try again in 7 seconds')
    })

    it("keeps a 503 sentence that was written for the person", () => {
      const result = handleBackendError(
        {
          statusCode: 503,
          data: {
            detail:
              "We couldn't confirm your sign-in just now. Please try again in a few seconds.",
          },
        },
        'upload file',
      )
      expect(result.message).to.equal(
        "We couldn't confirm your sign-in just now. Please try again in a few seconds.",
      )
    })

    it("keeps Python's 503 for an unreadable user record", () => {
      const detail =
        "We couldn't reach PipesHub's database just now. Please try again in a few seconds."
      const result = handleBackendError({ statusCode: 503, data: { detail } }, 'get team')
      expect(result).to.be.instanceOf(ServiceUnavailableError)
      expect(result.message).to.equal(detail)
    })

    // An unknown 5xx message is replaced however readable it looks: guessing
    // from shape is what let topology through.
    for (const [label, detail] of [
      ['a service name and address', 'connector-service connection refused at 10.0.0.4'],
      ['a store name', 'Qdrant connection refused'],
      ['a stack fragment', 'at DataSourceProcessor.onNewRecords (/app/src/processor.py:214)'],
      [
        'a connection string',
        'MongoServerError: connection refused to mongodb://pipeshub:hunter2@mongo-0.internal:27017/records',
      ],
      ['plain prose we never wrote', 'The upstream pipeline stalled while draining the queue.'],
    ] as [string, string][]) {
      it(`replaces a 503 carrying ${label}`, () => {
        const result = handleBackendError(
          { statusCode: 503, data: { detail } },
          'search',
        )
        expect(result.message).to.include('briefly unavailable')
        expect(result.message).to.not.include(detail)
      })
    }

    it('maps a 504 to a gateway timeout', () => {
      const result = handleBackendError({ statusCode: 504, data: {} }, 'search')
      expect(result).to.be.instanceOf(GatewayTimeoutError)
    })

    it('reads a request that timed out as a gateway timeout, not a failure', () => {
      const result = handleBackendError(new DOMException('The operation was aborted due to timeout', 'TimeoutError'), 'list MCP servers')
      expect(result).to.be.instanceOf(GatewayTimeoutError)
      expect(result.message).to.not.include('aborted')
    })
  })

  describe('when the service cannot be reached', () => {
    it('never blames the reader\'s network', () => {
      const error = new Error('fetch failed') as Error & { cause?: { code: string } }
      error.cause = { code: 'ECONNREFUSED' }
      const result = handleBackendError(error, 'list connectors')
      expect(result).to.be.instanceOf(ServiceUnavailableError)
      expect(result.message).to.equal(SERVICE_UNAVAILABLE_MESSAGE)
      expect(result.message).to.not.match(/your (network|internet) connection/i)
    })

    it('says the same when the request got no response at all', () => {
      const result = handleBackendError({ request: {} }, 'list connectors')
      expect(result).to.be.instanceOf(ServiceUnavailableError)
      expect(result.message).to.equal(SERVICE_UNAVAILABLE_MESSAGE)
    })
  })

  describe('a 409 from a knowledge base being deleted', () => {
    // kb_service.py KB_BEING_DELETED_REASON: the connector service words this refusal the same way everywhere.
    const PYTHON_WORDING = "This knowledge base is being deleted, so it can't be changed."

    it('carries its own error code, so a client can tell it from other conflicts', () => {
      expect(KB_BEING_DELETED_MESSAGE).to.equal(PYTHON_WORDING)
      const result = handleBackendError(
        { statusCode: 409, data: { detail: PYTHON_WORDING } },
        'update collection',
      ) as any
      expect(result.statusCode).to.equal(409)
      expect(result.code).to.equal('HTTP_KB_BEING_DELETED')
      expect(result.message).to.equal(PYTHON_WORDING)
    })

    it('leaves any other 409 as a conflict (the control)', () => {
      const result = handleBackendError(
        { statusCode: 409, data: { detail: "Folder 'a' already exists in KB root" } },
        'create folder',
      )
      expect(result).to.be.instanceOf(ConflictError)
      expect((result as ConflictError).code).to.equal('HTTP_CONFLICT')
    })
  })

  it('leaves an error we already mapped alone', () => {
    const already = new NotFoundError('That collection was deleted.')
    expect(handleBackendError(already, 'get collection')).to.equal(already)
  })

  // A-13: a `detail` without a status is not a service's refusal. A Postgres error carries one, which can quote a row.
  describe('an error with a detail but no status', () => {
    const OUR_500 =
      'Something went wrong while PipesHub tried to create the user. Please try again in a moment; if it keeps happening, ask your admin to check the services page.'

    // 23P01 (exclusion violation) is one `mapPgError` leaves as the raw driver error.
    it('is our 500 in our words for a raw Postgres error, never its detail', () => {
      const pgError = Object.assign(
        new DatabaseError('conflicting key value violates exclusion constraint "seats_email_excl"', 0, 'error'),
        { code: '23P01', detail: 'Key (email)=(alice@example.com) conflicts with existing key (email)=(alice@example.com).' },
      )
      const result = handleBackendError(pgError, 'create the user')
      expect(result).to.be.instanceOf(InternalServerError)
      expect((result as InternalServerError).statusCode).to.equal(500)
      expect(result.message).to.equal(OUR_500)
      expect(result.message).to.not.include('alice@example.com')
    })

    it('is our 500 for a bare `{ detail }` too', () => {
      const result = handleBackendError({ detail: 'Name is required' }, 'create the user')
      expect(result).to.be.instanceOf(InternalServerError)
      expect(result.message).to.equal(OUR_500)
    })

    it('still relays a detail that comes with a 4xx status', () => {
      const result = handleBackendError({ statusCode: 400, data: { detail: 'Name is required' } }, 'create the user')
      expect(result).to.be.instanceOf(BadRequestError)
      expect(result.message).to.equal('Name is required')
    })
  })

  // API1-P3: every status a service can send, against the rules (not the code): a 4xx keeps its status and words
  // (405/406 and the hop's own 4xx are our wiring: 500; 408 is our call timing out: 504), a 5xx is a 502 in our words (501 kept, 503/504
  // transient), anything else is our 500.
  describe('relays the service\'s status', () => {
    const WORDS = 'upstream words'
    const NAMED: Record<number, string> = {
      400: 'BAD_REQUEST', 401: 'UNAUTHORIZED', 402: 'PAYMENT_REQUIRED', 403: 'FORBIDDEN', 404: 'NOT_FOUND',
      409: 'CONFLICT', 410: 'GONE', 412: 'PRECONDITION_FAILED', 413: 'PAYLOAD_TOO_LARGE', 415: 'UNSUPPORTED_MEDIA_TYPE',
      422: 'UNPROCESSABLE_ENTITY', 423: 'LOCKED', 424: 'FAILED_DEPENDENCY', 429: 'TOO_MANY_REQUESTS',
      451: 'UNAVAILABLE_FOR_LEGAL_REASONS', 499: 'CLIENT_ERROR',
    }
    const WIRING = new Set([405, 406, 407, 411, 414, 417, 421, 426, 431])
    type Want = { status: number; code?: string; words: boolean; cause?: { status: number }; relaysCode: boolean }
    const expected = (sent: number): Want => {
      const ours = { status: 500, code: 'INTERNAL_SERVER_ERROR', words: false, cause: { status: sent }, relaysCode: false }
      if (!Number.isInteger(sent) || sent < 400 || sent > 599 || WIRING.has(sent)) return ours
      if (sent === 408) return { status: 504, code: 'GATEWAY_TIMEOUT', words: false, relaysCode: true }
      if (sent === 503 || sent === 504) return { status: sent, words: false, relaysCode: true }
      if (sent === 501) return { status: 501, code: 'NOT_IMPLEMENTED', words: false, cause: { status: 501 }, relaysCode: false }
      if (sent >= 500) return { status: 502, code: 'BAD_GATEWAY', words: false, cause: { status: sent }, relaysCode: sent === 502 }
      return { status: sent, code: NAMED[sent], words: true, relaysCode: true }
    }
    const statuses = [...Array.from({ length: 501 }, (_, i) => 100 + i), 450.5, 502.5]

    for (const sent of statuses) {
      const want = expected(sent)
      it(`${String(sent)} → ${String(want.status)}`, () => {
        const result = handleBackendError({ statusCode: sent, data: { detail: WORDS } }, 'do the thing') as BaseError
        expect(result.statusCode).to.equal(want.status)
        if (want.code) expect(result.code).to.equal(`HTTP_${want.code}`)
        else expect(result.code).to.match(/^HTTP_[A-Z]+(_[A-Z]+)*$/)
        if (want.words) expect(result.message).to.equal(WORDS)
        else expect(result.message).to.not.include(WORDS)
        expect((result as Error & { cause?: unknown }).cause).to.deep.equal(want.cause)

        const coded = handleBackendError(
          { statusCode: sent, data: { detail: { reasonCode: 'some_code', message: 'coded words' } } },
          'do the thing',
        ) as BaseError
        expect(coded.metadata?.reasonCode).to.equal(want.relaysCode ? 'some_code' : undefined)
      })
    }

    it('a status that is not a number is our 500', () => {
      const result = handleBackendError({ statusCode: '502', data: { detail: WORDS } }, 'do the thing')
      expect(result).to.be.instanceOf(InternalServerError)
      expect(result.message).to.not.include(WORDS)
    })

    it('a coded 402 keeps its code and its sentence (A-12)', () => {
      const result = handleBackendError(
        { statusCode: 402, data: { detail: { code: 'credits_exhausted', message: 'Out of credits.' } } },
        'chat',
      ) as BaseError
      expect(result).to.be.instanceOf(PaymentRequiredError)
      expect(result.message).to.equal('Out of credits.')
      expect(result.metadata?.reasonCode).to.equal('credits_exhausted')
    })

    it('a 408 keeps the Retry-After it came with', () => {
      const result = handleBackendError(
        { response: { status: 408, data: {}, headers: { 'retry-after': '7' } } },
        'do the thing',
      ) as BaseError
      expect(result).to.be.instanceOf(GatewayTimeoutError)
      expect(result.metadata).to.deep.equal({ retryAfter: '7' })
      expect(result.message).to.include('7 seconds')
    })

    it('a 408 keeps words a person wrote for the reader', () => {
      const words = "We couldn't reach PipesHub's database just now. Please try again in a few seconds."
      const result = handleBackendError({ statusCode: 408, data: { detail: words } }, 'do the thing')
      expect(result).to.be.instanceOf(GatewayTimeoutError)
      expect(result.message).to.equal(words)
    })

    it('a 4xx with no words and an empty status text reads the standard reason phrase', () => {
      const result = handleBackendError({ statusCode: 413, data: undefined, msg: '' }, 'upload')
      expect(result).to.be.instanceOf(LargePayloadError)
      expect(result.message).to.equal('Payload Too Large')
      expect(handleBackendError({ statusCode: 424, msg: 'Failed Dependency' }, 'upload').message).to.equal(
        'Failed Dependency',
      )
      expect(handleBackendError({ statusCode: 499, msg: '' }, 'upload').message).to.equal('Unknown error')
    })
  })

  // H3 RL-1..RL-7: a Python route's `{reasonCode, message}` arrives as a typed
  // error instead of JSON text inside a generic message.
  describe('a Python refusal with a machine code', () => {
    const reasonOf = (error: Error): unknown => (error as BaseError).metadata?.reasonCode

    it('RL-1: a 400 keeps its class, the inner sentence and the code (command and axios shapes)', () => {
      const detail = { reasonCode: 'runner_egress_invalid', message: "egress host 'bad_host!' is not a host name" }
      for (const failure of [
        { statusCode: 400, data: { detail } },
        { response: { status: 400, data: { detail } } },
      ]) {
        const result = handleBackendError(failure, 'Update MCP server runner settings')
        expect(result).to.be.instanceOf(BadRequestError)
        expect(result.message).to.equal("egress host 'bad_host!' is not a host name")
        expect(reasonOf(result)).to.equal('runner_egress_invalid')
      }
    })

    it('RL-2: a 409 stale manifest is a conflict with its code', () => {
      const result = handleBackendError(
        {
          statusCode: 409,
          data: { detail: { reasonCode: 'mcp_manifest_stale', message: 'reload the manifest', tool: 'search' } },
        },
        'Approve MCP server tool manifest',
      )
      expect(result).to.be.instanceOf(ConflictError)
      expect(result.message).to.equal('reload the manifest')
      expect(reasonOf(result)).to.equal('mcp_manifest_stale')
    })

    it('RL-3: `detail.code` and a top-level `reasonCode` are read the same way', () => {
      const coded = handleBackendError(
        { statusCode: 403, data: { detail: { code: 'publication_forbidden', message: 'Owners only' } } },
        'publish',
      )
      expect(coded).to.be.instanceOf(ForbiddenError)
      expect(coded.message).to.equal('Owners only')
      expect(reasonOf(coded)).to.equal('publication_forbidden')

      const topLevel = handleBackendError(
        { response: { status: 422, data: { reasonCode: 'runner_spec_invalid', message: 'not an image reference' } } },
        'update runner',
      )
      expect(topLevel).to.be.instanceOf(UnprocessableEntityError)
      expect(topLevel.message).to.equal('not an image reference')
      expect(reasonOf(topLevel)).to.equal('runner_spec_invalid')
    })

    for (const code of ['discovery_failed', 'mcp_url_refused', 'runner_start_failed']) {
      it(`RL-4: a 502 ${code} stays a 502 with its code and our own sentence`, () => {
        const upstream = 'Failed to connect to http://10.0.0.4:8090/mcp: connection refused'
        const result = handleBackendError(
          { statusCode: 502, data: { detail: { reasonCode: code, message: upstream } } },
          'Get MCP server tool manifest',
        )
        expect(result).to.be.instanceOf(BadGatewayError)
        expect((result as BaseError).statusCode).to.equal(502)
        expect(reasonOf(result)).to.equal(code)
        expect(result.message).to.equal(
          'Something went wrong while PipesHub tried to get MCP server tool manifest. Please try again in a moment; if it keeps happening, ask your admin to check the services page.',
        )
        expect(result.message).to.not.include('10.0.0.4')
      })
    }

    it('RL-5: a 502 without a code is a 502 with none; a 500 with a code is a 502 without it', () => {
      const bare = handleBackendError({ statusCode: 502, data: { detail: 'bad gateway' } }, 'list')
      expect(bare).to.be.instanceOf(BadGatewayError)
      expect(reasonOf(bare)).to.equal(undefined)
      for (const status of [500, 507]) {
        const coded = handleBackendError(
          { statusCode: status, data: { detail: { reasonCode: 'store_failed', message: 'mongo at 10.0.0.9' } } },
          'list',
        )
        expect(coded).to.be.instanceOf(BadGatewayError)
        expect(reasonOf(coded)).to.equal(undefined)
        expect(coded.message).to.not.include('10.0.0.9')
      }
    })

    it('RL-6: a 503 with a code keeps the transient sentence and adds the code', () => {
      const result = handleBackendError(
        {
          response: {
            status: 503,
            data: { detail: { reasonCode: 'mcp_manifest_unavailable', message: 'etcd read failed at 10.0.0.2' } },
            headers: { 'retry-after': '3' },
          },
        },
        'Get MCP server tool manifest',
      )
      expect(result).to.be.instanceOf(ServiceUnavailableError)
      expect(result.message).to.include('briefly unavailable')
      expect(result.message).to.not.include('10.0.0.2')
      expect((result as BaseError).metadata).to.deep.equal({ retryAfter: '3', reasonCode: 'mcp_manifest_unavailable' })
    })

    for (const [label, code] of [
      ['mixed case', 'Runner_Spec_Invalid'],
      ['spaces', 'runner spec invalid'],
      ['65 characters', `a${'b'.repeat(64)}`],
      ['a number', 42],
    ] as [string, unknown][]) {
      it(`RL-7: a code with ${label} is not relayed`, () => {
        const result = handleBackendError(
          { statusCode: 400, data: { detail: { reasonCode: code, message: 'no' } } },
          'update runner',
        )
        expect(result).to.be.instanceOf(BadRequestError)
        expect(reasonOf(result)).to.equal(undefined)
      })
    }

    it("RL-7: an upper-case code (a Private AI mode's refusal) is relayed as it was sent", () => {
      const result = handleBackendError(
        { statusCode: 400, data: { detail: { reasonCode: 'AI_MODE_MODEL_NOT_LOCAL', message: 'Mark it local.' } } },
        'update model',
      )
      expect(reasonOf(result)).to.equal('AI_MODE_MODEL_NOT_LOCAL')
    })

    it('RL-7: a string detail is read as before', () => {
      const result = handleBackendError({ statusCode: 400, data: { detail: 'Pick a folder.' } }, 'sync')
      expect(result.message).to.equal('Pick a folder.')
      expect((result as BaseError).metadata).to.equal(undefined)
    })
  })

  // The call carried a token Node signed: a 401/403 refuses Node, so the browser must not read it as its session or rights.
  describe('a refusal of a credential Node minted', () => {
    const OP = 'delete conversation artifacts'
    const SERVICE = { credential: 'service' } as const
    const causeOf = (error: Error) => (error as Error & { cause?: unknown }).cause

    for (const status of [401, 403]) {
      for (const [shape, failure] of [
        ['command', { statusCode: status, data: { detail: 'Invalid token' } }],
        ['axios', { response: { status, data: { detail: 'Invalid token' } } }],
      ] as const) {
        it(`a ${status} (${shape} shape) is our 502 in our words, its status the cause, classed misconfigured`, () => {
          const result = handleBackendError(failure, OP, SERVICE)
          expect(result).to.be.instanceOf(BadGatewayError)
          expect((result as BaseError).statusCode).to.equal(502)
          expect(result.message).to.equal(serverFailureMessage(OP))
          expect(isClientSafeError(result)).to.equal(true)
          expect(causeOf(result)).to.deep.equal({ status })
          expect(classifyRequestError(result, 502)).to.equal('misconfigured')
        })
      }

      it(`a ${status} with a typed refusal body carries no reasonCode`, () => {
        const result = handleBackendError(
          { statusCode: status, data: { detail: { reasonCode: 'scope_missing', message: 'needs entity:user:write' } } },
          OP,
          SERVICE,
        ) as BaseError
        expect(result).to.be.instanceOf(BadGatewayError)
        expect(result.metadata?.reasonCode).to.equal(undefined)
        expect(result.message).to.equal(serverFailureMessage(OP))
      })
    }

    for (const [status, type] of [
      [400, BadRequestError],
      [404, NotFoundError],
      [409, ConflictError],
      [422, UnprocessableEntityError],
    ] as const) {
      it(`a ${status} keeps its status and the service's words`, () => {
        const result = handleBackendError({ statusCode: status, data: { detail: 'their words' } }, OP, SERVICE)
        expect(result).to.be.instanceOf(type)
        expect((result as BaseError).statusCode).to.equal(status)
        expect(result.message).to.equal('their words')
      })
    }

    for (const status of [429, 503, 504]) {
      it(`a ${status} stays transient with its Retry-After`, () => {
        const result = handleBackendError(
          { response: { status, data: {}, headers: { 'retry-after': '7' } } },
          OP,
          SERVICE,
        ) as BaseError
        expect(result.statusCode).to.equal(status)
        expect(result.metadata?.retryAfter).to.equal('7')
      })
    }

    it('a 500 is the 502 it always was, classed upstream_5xx; a 502 keeps its code', () => {
      const failed = handleBackendError({ statusCode: 500, data: { detail: 'boom' } }, OP, SERVICE)
      expect(failed).to.be.instanceOf(BadGatewayError)
      expect(causeOf(failed)).to.deep.equal({ status: 500 })
      expect(classifyRequestError(failed, 502)).to.equal('upstream_5xx')
      const coded = { statusCode: 502, data: { detail: { reasonCode: 'runner_start_failed', message: 'x' } } }
      expect((handleBackendError(coded, OP, SERVICE) as BaseError).metadata?.reasonCode).to.equal('runner_start_failed')
    })

    it('an unreachable service is a 503 as without the option', () => {
      expect(handleBackendError(new TypeError('fetch failed'), OP, SERVICE)).to.be.instanceOf(ServiceUnavailableError)
    })

    it('without the option a 401/403 keeps its class and words (the caller\'s own credential)', () => {
      const expired = handleBackendError({ statusCode: 401, data: { detail: 'Could not validate credentials' } }, OP)
      const refused = handleBackendError({ statusCode: 403, data: { detail: 'You do not own this' } }, OP)
      expect(expired).to.be.instanceOf(UnauthorizedError)
      expect(expired.message).to.equal('Could not validate credentials')
      expect(refused).to.be.instanceOf(ForbiddenError)
      expect(refused.message).to.equal('You do not own this')
    })

    it('an error already mapped comes back as the same instance', () => {
      const mapped = new UnauthorizedError('already mapped')
      expect(handleBackendError(mapped, OP, SERVICE)).to.equal(mapped)
    })
  })

  // The call's own upstream.call.end line and the error middleware's line report it; this layer only maps.
  describe('logs nothing; the cause tells the middleware why', () => {
    afterEach(() => sinon.restore())

    it('writes no record for any input', () => {
      const levels = (['error', 'warn', 'info', 'debug'] as const).map((level) => sinon.stub(Logger.prototype, level))
      const inputs: unknown[] = [
        { statusCode: 400, data: { detail: 'refused' } },
        { statusCode: 404, data: { detail: 'gone' } },
        { statusCode: 405, data: { detail: 'Method Not Allowed' } },
        { statusCode: 429, data: { detail: 'slow down' } },
        { statusCode: 500, data: { detail: 'broke for alice@example.com' } },
        { statusCode: 502, data: { detail: 'broke' } },
        { statusCode: 500, data: { detail: 'ECONNREFUSED' } },
        new Error('no status'),
        Object.assign(new TypeError('fetch failed'), { cause: Object.assign(new Error('x'), { code: 'ECONNREFUSED' }) }),
        'not an object',
      ]
      for (const input of inputs) handleBackendError(input, 'create connector')
      expect(levels.map((stub) => stub.callCount)).to.deep.equal([0, 0, 0, 0])
    })

    for (const [status, type, answered, errorClass, cause] of [
      [500, BadGatewayError, 502, 'upstream_5xx', { status: 500 }],
      [502, BadGatewayError, 502, 'upstream_5xx', { status: 502 }],
      [501, NotImplementedError, 501, 'upstream_5xx', { status: 501 }],
      [408, GatewayTimeoutError, 504, 'timeout', undefined],
      [405, InternalServerError, 500, 'internal', { status: 405 }],
      [410, GoneError, 410, 'not_found', undefined],
      [413, LargePayloadError, 413, 'bad_request', undefined],
    ] as const) {
      it(`a ${String(status)} from the service is our ${String(answered)} classed ${errorClass}`, () => {
        const result = handleBackendError({ statusCode: status, data: { detail: 'broke' } }, 'create connector')
        expect(result).to.be.instanceOf(type)
        expect((result as BaseError).statusCode).to.equal(answered)
        expect(classifyRequestError(result, answered)).to.equal(errorClass)
        expect((result as Error & { cause?: unknown }).cause).to.deep.equal(cause)
      })
    }

    it('a failure with no status keeps an Error as the cause, never a JSON parse message that quotes the body', () => {
      const parse = new SyntaxError('Unexpected token < in JSON at position 0: "<html>alice@example.com"')
      const parsed = handleBackendError(parse, 'Search') as Error & { cause?: Error }
      expect(parsed).to.be.instanceOf(InternalServerError)
      expect(parsed.cause).to.be.instanceOf(SyntaxError)
      expect(parsed.cause!.message).to.not.include('alice@example.com')
      expect(classifyRequestError(parsed, 500)).to.equal('internal')

      const bug = new TypeError("Cannot read properties of undefined (reading 'data')")
      expect((handleBackendError(bug, 'Search') as Error & { cause?: unknown }).cause).to.equal(bug)

      const plain = handleBackendError({ message: 'odd', data: { secret: 'x' } }, 'Search') as Error & { cause?: unknown }
      expect(plain.cause).to.equal(undefined)
    })
  })
})

describe('unansweredCallError', () => {
  const withCode = (code: string) =>
    Object.assign(new TypeError('fetch failed'), { cause: Object.assign(new Error(code), { code }) })

  beforeEach(() => {
    sinon.stub(Logger.prototype, 'error')
  })

  afterEach(() => {
    sinon.restore()
  })

  for (const code of ['ECONNREFUSED', 'ENOTFOUND', 'ECONNRESET', 'EPIPE']) {
    it(`is a 503 with the shared message when fetch failed with ${code}`, () => {
      const result = unansweredCallError(withCode(code))
      expect(result).to.be.instanceOf(ServiceUnavailableError)
      expect(result!.message).to.equal(SERVICE_UNAVAILABLE_MESSAGE)
    })
  }

  it("is a 503 for axios's request that got no response", () => {
    const result = unansweredCallError({ code: 'ECONNREFUSED', request: {} })
    expect(result).to.be.instanceOf(ServiceUnavailableError)
  })

  it("is a 503 for axios's network failure and a broken pipe", () => {
    expect(unansweredCallError({ code: 'ERR_NETWORK', request: {} })).to.be.instanceOf(ServiceUnavailableError)
    expect(unansweredCallError({ code: 'EPIPE', request: {} })).to.be.instanceOf(ServiceUnavailableError)
  })

  for (const code of ['ECONNABORTED', 'ETIMEDOUT']) {
    it(`is a 504 for axios's own timeout (${code})`, () => {
      expect(unansweredCallError({ code, request: {} })).to.be.instanceOf(GatewayTimeoutError)
    })
  }

  it('is null for an axios timeout code on a call the service answered', () => {
    expect(unansweredCallError({ code: 'ECONNABORTED', request: {}, response: { status: 502 } })).to.equal(null)
  })

  it('stays a 503 when fetch timed out connecting (ETIMEDOUT as the cause)', () => {
    expect(unansweredCallError(withCode('ETIMEDOUT'))).to.be.instanceOf(ServiceUnavailableError)
  })

  it('is null for an axios request that failed on a certificate', () => {
    expect(unansweredCallError({ code: 'ERR_TLS_CERT_ALTNAME_INVALID', request: {} })).to.equal(null)
    expect(unansweredCallError({ code: 'CERT_HAS_EXPIRED', request: {} })).to.equal(null)
  })

  it('is a 504 for a timed-out call', () => {
    const result = unansweredCallError(new DOMException('timed out', 'TimeoutError'))
    expect(result).to.be.instanceOf(GatewayTimeoutError)
  })

  it('is null for a call the service answered, whatever its words', () => {
    expect(unansweredCallError({ statusCode: 502, message: 'fetch failed' })).to.equal(null)
    expect(unansweredCallError({ response: { status: 500 }, request: {} })).to.equal(null)
  })

  it('is null for a request without response that carries a validation detail', () => {
    expect(unansweredCallError({ request: {}, detail: 'name is required' })).to.equal(null)
  })

  it('is null for a fetch that failed for a reason retrying will not fix', () => {
    expect(unansweredCallError(withCode('ERR_TLS_CERT_ALTNAME_INVALID'))).to.equal(null)
    expect(unansweredCallError(withCode('UND_ERR_REQ_CONTENT_LENGTH_MISMATCH'))).to.equal(null)
  })

  describe('an answer cut before its end (undici\'s HTTPParserError)', () => {
    const parserError = (reason: string, code?: string) =>
      Object.assign(new TypeError('terminated'), {
        cause: Object.assign(new Error(`Response does not match the HTTP/1.1 protocol (${reason})`), {
          name: 'HTTPParserError',
          code,
        }),
      })

    for (const code of [undefined, 'HPE_INVALID_EOF_STATE']) {
      it(`is unavailable, a 503, with ${code ?? 'no code'}`, () => {
        const cut = parserError('Invalid EOF state', code)
        expect(unansweredKind(cut)).to.equal('unavailable')
        expect(unansweredCallError(cut)).to.be.instanceOf(ServiceUnavailableError)
      })
    }

    it('is null for an answer that is not valid HTTP, and for the same words from another error', () => {
      expect(unansweredKind(parserError('Invalid header token'))).to.equal(null)
      expect(unansweredKind(parserError('Invalid header token', 'HPE_INVALID_HEADER_TOKEN'))).to.equal(null)
      const other = Object.assign(new TypeError('x'), { cause: new Error('Invalid EOF state') })
      expect(unansweredKind(other)).to.equal(null)
    })
  })

  it('is null for anything that is not a failed call', () => {
    expect(unansweredCallError(new Error('boom'))).to.equal(null)
    expect(unansweredCallError(new DOMException('aborted', 'AbortError'))).to.equal(null)
    expect(unansweredCallError(null)).to.equal(null)
    expect(unansweredCallError('fetch failed')).to.equal(null)
  })

  it('does not log, and keeps the unanswered call as the cause', () => {
    const original = withCode('ECONNREFUSED')
    const result = unansweredCallError(original)
    expect((Logger.prototype.error as sinon.SinonStub).called).to.be.false
    expect((result as Error & { cause?: unknown }).cause).to.equal(original)
    expect(Object.keys(result!)).to.not.include('cause')
    const timeout = new DOMException('timed out', 'TimeoutError')
    expect((unansweredCallError(timeout) as Error & { cause?: unknown }).cause).to.equal(timeout)
  })

  it('names the kind of failure without mapping it', () => {
    expect(unansweredKind(withCode('ECONNREFUSED'))).to.equal('unavailable')
    expect(unansweredKind({ code: 'ETIMEDOUT', request: {} })).to.equal('timeout')
    expect(unansweredKind(new DOMException('timed out', 'TimeoutError'))).to.equal('timeout')
    expect(unansweredKind({ response: { status: 502 }, request: {} })).to.equal(null)
    expect(unansweredKind(new TypeError('x is not a function'))).to.equal(null)
  })

  it('gives handleBackendError the same answer', () => {
    expect(handleBackendError(withCode('ECONNREFUSED'), 'Search')).to.be.instanceOf(ServiceUnavailableError)
    expect(handleBackendError({ code: 'ECONNREFUSED', request: {} }, 'Search')).to.be.instanceOf(ServiceUnavailableError)
    expect(handleBackendError(new DOMException('timed out', 'TimeoutError'), 'Search')).to.be.instanceOf(GatewayTimeoutError)
  })
})

// E5: what Node sends the browser for a Python refusal is the refusal's words, never JSON text, and a
// validation failure names its fields.
describe('handleBackendError: a Python refusal reaches the reader as words', () => {
  const metadataOf = (error: Error): Record<string, unknown> => (error as BaseError).metadata ?? {}

  describe('an object detail without a code', () => {
    it('a skill edit conflict reads its message and keeps its other fields as details', () => {
      const detail = {
        message: 'This skill was changed by someone else. Reload it and try again.',
        currentUpdatedAt: 1764000000000,
        currentVersion: '1.0.3',
      }
      for (const failure of [
        { statusCode: 409, data: { detail } },
        { response: { status: 409, data: { detail } } },
      ]) {
        const result = handleBackendError(failure, 'update skill')
        expect(result).to.be.instanceOf(ConflictError)
        expect(result.message).to.equal(detail.message)
        expect(result.message).to.not.include('{')
        expect(metadataOf(result).relayedDetails).to.deep.equal({
          currentUpdatedAt: 1764000000000,
          currentVersion: '1.0.3',
        })
        expect(metadataOf(result)).to.not.have.property('reasonCode')
      }
    })

    it('a refusal with only `error` reads that string, and keeps the blockers', () => {
      const result = handleBackendError(
        { statusCode: 409, data: { detail: { error: 'not_switchable', blockers: ['serving_off', 'store_unsupported'] } } },
        'set permission filter',
      )
      expect(result).to.be.instanceOf(ConflictError)
      expect(result.message).to.equal('not_switchable')
      expect(metadataOf(result).relayedDetails).to.deep.equal({
        error: 'not_switchable',
        blockers: ['serving_off', 'store_unsupported'],
      })
    })

    it('`message` wins over `error`', () => {
      const result = handleBackendError(
        { statusCode: 400, data: { detail: { error: 'bad_mode', message: 'Pick a mode first.' } } },
        'save',
      )
      expect(result.message).to.equal('Pick a mode first.')
    })

    it('an object with no words falls back to the status text, never JSON', () => {
      const result = handleBackendError(
        { statusCode: 409, data: { detail: { currentUpdatedAt: 1, usedBy: ['a'] } } },
        'update skill',
      )
      expect(result).to.be.instanceOf(ConflictError)
      expect(result.message).to.equal('Conflict')
      expect(metadataOf(result).relayedDetails).to.deep.equal({ currentUpdatedAt: 1, usedBy: ['a'] })
    })

    it('a 429 with an object detail keeps its message, not JSON', () => {
      const result = handleBackendError(
        { statusCode: 429, data: { detail: { message: 'You have sent too many requests.', limit: 5 } } },
        'search',
      )
      expect(result).to.be.instanceOf(TooManyRequestsError)
      expect(result.message).to.equal('You have sent too many requests.')
    })

    it('a 5xx keeps our sentence and carries none of the service\'s fields', () => {
      const result = handleBackendError(
        { statusCode: 500, data: { detail: { message: 'db down at 10.0.0.4', host: '10.0.0.4' } } },
        'update skill',
      )
      expect(result).to.be.instanceOf(BadGatewayError)
      expect(result.message).to.equal(serverFailureMessage('update skill'))
      expect(metadataOf(result)).to.not.have.property('relayedDetails')
      expect(metadataOf(result)).to.not.have.property('fieldErrors')
    })
  })

  describe('a FastAPI validation array (422)', () => {
    const stock = [
      { type: 'missing', loc: ['body', 'email'], msg: 'Field required', input: {} },
      { type: 'missing', loc: ['body', 'connector_id'], msg: 'Field required', input: {} },
    ]

    it('names the field of each entry whose sentence does not, and fills fieldErrors', () => {
      const result = handleBackendError({ statusCode: 422, data: { detail: stock } }, 'create connector')
      expect(result).to.be.instanceOf(UnprocessableEntityError)
      expect(result.message).to.equal('Email: Field required; Connector id: Field required')
      expect(metadataOf(result).fieldErrors).to.deep.equal([
        { field: 'email', message: 'Field required' },
        { field: 'connector_id', message: 'Field required' },
      ])
    })

    it('prefers the summary a service sends with the list, and still names the fields', () => {
      const detail = [
        { type: 'missing', loc: ['body', 'query'], msg: 'Query is required.' },
        { type: 'string_too_long', loc: ['body', 'filters', 'apps', 0], msg: 'Apps must be at most 64 characters.' },
      ]
      const result = handleBackendError(
        { response: { status: 422, data: { message: 'Query is required. Apps must be at most 64 characters.', detail } } },
        'search',
      )
      expect(result.message).to.equal('Query is required. Apps must be at most 64 characters.')
      expect(metadataOf(result).fieldErrors).to.deep.equal([
        { field: 'query', message: 'Query is required.' },
        { field: 'filters.apps.0', message: 'Apps must be at most 64 characters.' },
      ])
    })

    it('labels a camelCase or nested field from its last name', () => {
      const result = handleBackendError(
        {
          statusCode: 422,
          data: { detail: [{ loc: ['body', 'settings', 'baseUrl'], msg: 'Input should be a valid URL' }] },
        },
        'save',
      )
      expect(result.message).to.equal('Base url: Input should be a valid URL')
      expect(metadataOf(result).fieldErrors).to.deep.equal([
        { field: 'settings.baseUrl', message: 'Input should be a valid URL' },
      ])
    })

    it('an entry with no field keeps its sentence and adds no field error', () => {
      const result = handleBackendError(
        { statusCode: 422, data: { detail: [{ loc: ['body'], msg: 'The request couldn\'t be read.' }] } },
        'save',
      )
      expect(result.message).to.equal("The request couldn't be read.")
      expect(metadataOf(result)).to.not.have.property('fieldErrors')
    })
  })
})
