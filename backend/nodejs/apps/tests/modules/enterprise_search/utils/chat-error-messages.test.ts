import 'reflect-metadata'
import { expect } from 'chai'
import {
  CHAT_ERROR_MESSAGES,
  userFacingChatError,
  userFacingAIResponseError,
  userFacingStatusError,
} from '../../../../src/modules/enterprise_search/utils/chat-error-messages'
import { handleBackendError, SERVICE_UNAVAILABLE_MESSAGE } from '../../../../src/libs/errors/backend-error'
import {
  BadRequestError,
  InternalServerError,
  ServiceUnavailableError,
} from '../../../../src/libs/errors/http.errors'
import { AIRequestRefusedError, refusalFrom, useAdminRefusals } from '../../../../src/modules/enterprise_search/utils/ai-stream'
import { NOT_ALLOWED_TEXT, notAllowed, testAdminRefusals } from '../helpers/admin-refusals'

describe('enterprise_search/utils/chat-error-messages', () => {
  describe('userFacingChatError', () => {
    it('turns a dropped connection into the interrupted message', () => {
      const reset = Object.assign(new Error('read ECONNRESET'), { code: 'ECONNRESET' })
      expect(userFacingChatError(reset)).to.equal(CHAT_ERROR_MESSAGES.interrupted)
      expect(userFacingChatError(new Error('terminated'))).to.equal(CHAT_ERROR_MESSAGES.interrupted)
      expect(userFacingChatError(new Error('socket hang up'))).to.equal(CHAT_ERROR_MESSAGES.interrupted)
      const undici = Object.assign(new Error('fetch failed'), { cause: { code: 'UND_ERR_SOCKET' } })
      expect(userFacingChatError(undici)).to.equal(CHAT_ERROR_MESSAGES.interrupted)
    })

    it('says the service could not be reached when opening the connection times out', () => {
      const connectTimeout = Object.assign(new Error('fetch failed'), { cause: { code: 'UND_ERR_CONNECT_TIMEOUT' } })
      expect(userFacingChatError(connectTimeout)).to.equal(CHAT_ERROR_MESSAGES.unavailable)
    })

    it('keeps a mapped connect timeout on the unreachable message', () => {
      const nested = Object.assign(new Error('Connect Timeout Error'), { code: 'UND_ERR_CONNECT_TIMEOUT' })
      const opened = Object.assign(new TypeError('fetch failed'), { cause: nested })
      const mapped = new ServiceUnavailableError(SERVICE_UNAVAILABLE_MESSAGE)
      Object.defineProperty(mapped, 'cause', { value: opened })
      expect(userFacingChatError(mapped)).to.equal(CHAT_ERROR_MESSAGES.unavailable)
    })

    it('says the answer was interrupted when the connection stalls with ETIMEDOUT', () => {
      const stalled = Object.assign(new Error('fetch failed'), { cause: { code: 'ETIMEDOUT' } })
      expect(userFacingChatError(stalled)).to.equal(CHAT_ERROR_MESSAGES.interrupted)
    })

    it('says PipesHub is unavailable when the answering service cannot be reached', () => {
      const refused = Object.assign(new Error('fetch failed'), { cause: { code: 'ECONNREFUSED' } })
      expect(userFacingChatError(refused)).to.equal(CHAT_ERROR_MESSAGES.unavailable)
      expect(userFacingChatError(new Error('fetch failed'))).to.equal(CHAT_ERROR_MESSAGES.unavailable)
      expect(CHAT_ERROR_MESSAGES.unavailable).to.match(/couldn't be reached/)
      expect(CHAT_ERROR_MESSAGES.unavailable).to.match(/may be restarting/)
    })

    it('keeps a mapped refused connection on the unreachable message', () => {
      const refused = Object.assign(new Error('fetch failed'), { cause: { code: 'ECONNREFUSED' } })
      const mapped = new ServiceUnavailableError(SERVICE_UNAVAILABLE_MESSAGE)
      Object.defineProperty(mapped, 'cause', { value: refused })
      expect(userFacingChatError(mapped)).to.equal(CHAT_ERROR_MESSAGES.unavailable)
    })

    it('keeps a mapped connection that broke after it opened on the interrupted message', () => {
      const mapped = (cause: unknown) => {
        const error = new ServiceUnavailableError(SERVICE_UNAVAILABLE_MESSAGE)
        Object.defineProperty(error, 'cause', { value: cause })
        return error
      }
      const reset = Object.assign(new Error('fetch failed'), { cause: { code: 'ECONNRESET' } })
      const pipe = Object.assign(new Error('fetch failed'), { cause: { code: 'EPIPE' } })
      const socket = Object.assign(new Error('fetch failed'), { cause: { code: 'UND_ERR_SOCKET' } })
      expect(userFacingChatError(mapped(reset))).to.equal(CHAT_ERROR_MESSAGES.interrupted)
      expect(userFacingChatError(mapped(pipe))).to.equal(CHAT_ERROR_MESSAGES.interrupted)
      expect(userFacingChatError(mapped(socket))).to.equal(CHAT_ERROR_MESSAGES.interrupted)
      expect(userFacingChatError(mapped({ code: 'ECONNRESET', request: {} }))).to.equal(
        CHAT_ERROR_MESSAGES.interrupted,
      )
      expect(userFacingChatError(new ServiceUnavailableError(SERVICE_UNAVAILABLE_MESSAGE))).to.equal(
        CHAT_ERROR_MESSAGES.unavailable,
      )
    })

    it('says a 503 is briefly unavailable, not that the service could not be reached', () => {
      expect(userFacingChatError(new ServiceUnavailableError('AI Service is down'))).to.equal(
        CHAT_ERROR_MESSAGES.brieflyUnavailable,
      )
      expect(CHAT_ERROR_MESSAGES.brieflyUnavailable).to.not.match(/couldn't be reached|may be restarting|unreachable/)
    })

    it('tells a person refused by a full worker that PipesHub is busy, not that a service is away', () => {
      const busy = 'PipesHub is answering a lot of questions right now. Please try again in a minute.'
      const answer = { status: 503, data: { detail: busy } }
      expect(userFacingChatError(handleBackendError({ response: answer }, 'Chat Stream'))).to.equal(busy)
      expect(userFacingAIResponseError({ statusCode: 503, data: answer.data })).to.equal(busy)
    })

    it('keeps a deliberate 4xx message, which already speaks to the user', () => {
      const msg = 'No AI model is set up for this workspace yet.'
      expect(userFacingChatError(new BadRequestError(msg))).to.equal(msg)
    })

    it("keeps the words of a refusal only an admin can lift, and a malformed request's general text", () => {
      useAdminRefusals(testAdminRefusals)
      try {
        expect(userFacingChatError(refusalFrom(403, notAllowed))).to.equal(NOT_ALLOWED_TEXT)
      } finally {
        useAdminRefusals(undefined)
      }
      expect(userFacingChatError(new AIRequestRefusedError('REQUEST_VERSION_UNSUPPORTED'))).to.equal(
        CHAT_ERROR_MESSAGES.failed,
      )
    })

    it('never passes raw error text through for anything else', () => {
      expect(userFacingChatError(new Error("Cannot read properties of undefined (reading 'id')"))).to.equal(
        CHAT_ERROR_MESSAGES.failed,
      )
      expect(userFacingChatError(new InternalServerError('Mongo write failed'))).to.equal(
        CHAT_ERROR_MESSAGES.failed,
      )
      expect(userFacingChatError(undefined)).to.equal(CHAT_ERROR_MESSAGES.failed)
    })
  })

  describe('userFacingStatusError', () => {
    it('keeps a 4xx message and replaces 5xx text', () => {
      expect(userFacingStatusError(400, 'That model name is not valid.')).to.equal('That model name is not valid.')
      expect(userFacingStatusError(503, 'upstream connect error')).to.equal(CHAT_ERROR_MESSAGES.brieflyUnavailable)
      expect(userFacingStatusError(502, 'bad gateway')).to.equal(CHAT_ERROR_MESSAGES.brieflyUnavailable)
      expect(userFacingStatusError(504, 'This took longer than expected to respond.')).to.equal(
        CHAT_ERROR_MESSAGES.timedOut,
      )
      expect(CHAT_ERROR_MESSAGES.timedOut).to.not.match(/couldn't be reached|may be restarting|unreachable|too busy/)
      expect(userFacingStatusError(500, 'KeyError: llm')).to.equal(CHAT_ERROR_MESSAGES.failed)
      expect(userFacingStatusError(undefined, 'x')).to.equal(CHAT_ERROR_MESSAGES.failed)
    })
  })

  describe('userFacingAIResponseError', () => {
    it('uses the classified body message for a 4xx, never the status text', () => {
      expect(userFacingAIResponseError({ statusCode: 400, data: { detail: 'Shorten your message.' } })).to.equal(
        'Shorten your message.',
      )
      expect(userFacingAIResponseError({ statusCode: 422, data: { error: { message: 'Pick a model.' } } })).to.equal(
        'Pick a model.',
      )
      expect(userFacingAIResponseError({ statusCode: 400, data: null })).to.equal(CHAT_ERROR_MESSAGES.failed)
    })

    it('falls back to the standard text for a 4xx body with no usable message', () => {
      expect(
        userFacingAIResponseError({
          statusCode: 400,
          data: { detail: '   ', message: 42, error: { message: '' }, trace: 'Traceback (most recent call last)' },
        }),
      ).to.equal(CHAT_ERROR_MESSAGES.failed)
    })

    it('skips a blank detail and uses the next field that has words', () => {
      expect(
        userFacingAIResponseError({ statusCode: 400, data: { detail: '  ', message: 'Pick a model first.' } }),
      ).to.equal('Pick a model first.')
    })

    it('replaces 5xx bodies and a 200 with no answer', () => {
      expect(userFacingAIResponseError({ statusCode: 502, data: { detail: 'bad gateway' } })).to.equal(
        CHAT_ERROR_MESSAGES.brieflyUnavailable,
      )
      expect(userFacingAIResponseError({ statusCode: 503, data: { detail: 'model busy' } })).to.equal(
        CHAT_ERROR_MESSAGES.brieflyUnavailable,
      )
      expect(userFacingAIResponseError({ statusCode: 504, data: { detail: 'model timed out' } })).to.equal(
        CHAT_ERROR_MESSAGES.timedOut,
      )
      expect(userFacingAIResponseError({ statusCode: 200, data: null })).to.equal(CHAT_ERROR_MESSAGES.failed)
      expect(userFacingAIResponseError(undefined)).to.equal(CHAT_ERROR_MESSAGES.failed)
    })
  })
})
