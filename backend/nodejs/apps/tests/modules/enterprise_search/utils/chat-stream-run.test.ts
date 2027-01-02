import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { EventEmitter } from 'events'
import type { Request } from 'express'
import { Logger } from '../../../../src/libs/services/logger.service'
import {
  getRequestContext,
  runWithRequestContext,
  RequestContextStore,
} from '../../../../src/libs/context/request-context'
import {
  BadRequestError,
  InternalServerError,
  NotFoundError,
  PaymentRequiredError,
  TooManyRequestsError,
} from '../../../../src/libs/errors/http.errors'
import * as errorClass from '../../../../src/libs/utils/error-class'
import type { IAIResponse } from '../../../../src/modules/enterprise_search/types/conversation.interfaces'
import { LeaseLostError } from '../../../../src/modules/enterprise_search/services/conversation/turn/run-lease'
import {
  ChatStreamRun,
  logBadFrame,
  QUEUED_AFTER_MS,
  safeCode,
  StreamEnd,
} from '../../../../src/modules/enterprise_search/utils/chat-stream-run'

interface Rec {
  level: string
  message: string
  meta: Record<string, unknown>
}

type FakeRes = EventEmitter & { writableEnded: boolean }

const makeRes = (): FakeRes => Object.assign(new EventEmitter(), { writableEnded: false })
const req = {} as Request
const answer = (overrides: Partial<IAIResponse> = {}): IAIResponse =>
  ({ answer: 'ok', citations: [], answerMatchType: 'Exact Match', ...overrides }) as IAIResponse
const refused = (status: number): Error =>
  Object.assign(new Error('Service said no'), { response: { status } })
const unavailable = (): Error =>
  Object.assign(new TypeError('terminated'), { cause: { code: 'UND_ERR_SOCKET' } })

describe('ChatStreamRun', () => {
  let recs: Rec[]

  beforeEach(() => {
    recs = []
    for (const level of ['error', 'warn', 'info', 'debug'] as const) {
      sinon.stub(Logger.prototype, level).callsFake(function (message: string, meta?: unknown) {
        recs.push({ level, message, meta: (meta ?? {}) as Record<string, unknown> })
      } as never)
    }
  })
  afterEach(() => sinon.restore())

  const ends = (): Rec[] => recs.filter((r) => r.message === 'chat_stream.end')
  const onlyEnd = (): Rec => {
    expect(ends()).to.have.length(1)
    return ends()[0] as Rec
  }

  describe('open: a question the AI service has not taken yet', () => {
    let clock: sinon.SinonFakeTimers
    beforeEach(() => { clock = sinon.useFakeTimers() })
    afterEach(() => clock.restore())

    const streaming = () => Object.assign(makeRes(), { headersSent: true, write: sinon.stub(), flush: sinon.stub() })
    const opensAfter = (ms: number) => () => new Promise<string>((resolve) => { setTimeout(() => resolve('stream'), ms) })
    /** What a page reads as "Waiting to start…". */
    const queued = { type: 'STATE_SNAPSHOT', snapshot: { status: 'queued' } }

    it('is told that it waits, once, and then goes on as any other', async () => {
      const res = streaming()
      const opened = new ChatStreamRun(req, res as never).open(opensAfter(20_000))
      await clock.tickAsync(QUEUED_AFTER_MS - 1)
      expect(res.write.callCount, 'not while a quick start is still possible').to.equal(0)
      await clock.tickAsync(1)
      expect(res.write.callCount).to.equal(1)
      const frame = String(res.write.firstCall.args[0])
      expect(JSON.parse(frame.slice(frame.indexOf('{')))).to.deep.include(queued)
      expect(res.flush.callCount).to.equal(1)
      await clock.tickAsync(20_000)
      expect(await opened).to.equal('stream')
      expect(res.write.callCount).to.equal(1)
    })

    it('nothing is said when it starts at once, when it is refused, or once the client left', async () => {
      const quick = streaming()
      const first = new ChatStreamRun(req, quick as never).open(opensAfter(200))
      const refusedOne = streaming()
      const second = new ChatStreamRun(req, refusedOne as never).open(async () => { throw refused(503) }).catch(() => 'refused')
      const left = streaming()
      const third = new ChatStreamRun(req, left as never).open(opensAfter(5_000))
      left.writableEnded = true
      await clock.tickAsync(10_000)
      expect(await Promise.all([first, second, third])).to.deep.equal(['stream', 'refused', 'stream'])
      expect(quick.write.callCount + refusedOne.write.callCount + left.write.callCount).to.equal(0)
    })

    it('nothing is written before the head of the answer: a refusal still has its own status', async () => {
      const res = Object.assign(streaming(), { headersSent: false })
      const opened = new ChatStreamRun(req, res as never).open(opensAfter(5_000))
      await clock.tickAsync(5_000)
      await opened
      expect(res.write.callCount).to.equal(0)
    })
  })

  describe('observe', () => {
    it('counts bytes, not characters', () => {
      const run = new ChatStreamRun(req, makeRes())
      run.observe('é€')
      run.observe(Buffer.from('ab'))
      run.end({ kind: 'answered' })
      expect(onlyEnd().meta.bytes).to.equal(Buffer.byteLength('é€') + 2)
    })

    it('counts frame terminators inside a chunk, across two chunks, and back to back', () => {
      const run = new ChatStreamRun(req, makeRes())
      run.observe('event: A\ndata: 1\n\nevent: B\ndata: 2\n')
      run.observe('\nevent: C\n\n\n\n')
      run.end({ kind: 'answered' })
      expect(onlyEnd().meta.events).to.equal(4)
    })

    it('does not count one lone newline at a chunk end twice', () => {
      const run = new ChatStreamRun(req, makeRes())
      run.observe('a\n')
      run.observe('b\n')
      run.observe('\n')
      run.end({ kind: 'answered' })
      expect(onlyEnd().meta.events).to.equal(1)
    })

    it('sets the first-byte time once', () => {
      const clock = sinon.useFakeTimers({ now: 1000, toFake: ['Date'] })
      const run = new ChatStreamRun(req, makeRes())
      clock.tick(30)
      run.observe('a')
      clock.tick(50)
      run.observe('b')
      clock.tick(20)
      run.end({ kind: 'answered' })
      expect(onlyEnd().meta).to.include({ ttfb_ms: 30, duration_ms: 100 })
    })

    it('leaves the first-byte time out when nothing arrived', () => {
      const run = new ChatStreamRun(req, makeRes())
      run.end({ kind: 'answered' })
      expect(onlyEnd().meta.ttfb_ms).to.equal(undefined)
      expect(onlyEnd().meta).to.include({ events: 0, bytes: 0 })
    })
  })

  describe('end: answered', () => {
    const cases: Array<{ name: string; feed: (run: ChatStreamRun) => void; expected: Record<string, unknown>; level: string }> = [
      {
        name: 'a Stop is cancelled at INFO',
        feed: (run) => run.sawResult(answer({ status: 'stopped' })),
        expected: { reason: 'cancelled', outcome: 'partial' },
        level: 'info',
      },
      {
        name: 'a classified failure answer is an upstream error with its code',
        feed: (run) => run.sawResult(answer({ answerMatchType: 'Error' as never, errorCode: 'llm_provider_error' })),
        expected: { reason: 'upstream_error', outcome: 'failure', error_class: 'upstream_5xx', code: 'llm_provider_error' },
        level: 'warn',
      },
      {
        name: 'an answer is completed at INFO',
        feed: (run) => run.sawResult(answer()),
        expected: { reason: 'completed', outcome: 'success' },
        level: 'info',
      },
      {
        name: 'a RUN_ERROR is an upstream error with its code',
        feed: (run) => run.sawRunError(' llm_config '),
        expected: { reason: 'upstream_error', outcome: 'failure', error_class: 'upstream_5xx', code: 'llm_config' },
        level: 'warn',
      },
      {
        name: 'neither is no_response',
        feed: () => undefined,
        expected: { reason: 'upstream_error', outcome: 'failure', error_class: 'upstream_5xx', code: 'no_response' },
        level: 'warn',
      },
      {
        name: 'the last result wins',
        feed: (run) => {
          run.sawResult(answer({ status: 'stopped' }))
          run.sawResult(answer())
        },
        expected: { reason: 'completed' },
        level: 'info',
      },
      {
        name: 'an answer after a RUN_ERROR is completed at INFO',
        feed: (run) => {
          run.sawRunError('llm_config')
          run.sawResult(answer())
        },
        expected: { reason: 'completed', outcome: 'success' },
        level: 'info',
      },
      {
        name: 'the first RUN_ERROR code wins',
        feed: (run) => {
          run.sawRunError('first_code')
          run.sawRunError('second_code')
        },
        expected: { code: 'first_code' },
        level: 'warn',
      },
      {
        name: 'free text as a code is logged as unknown_error',
        feed: (run) => run.sawRunError('The provider said: no'),
        expected: { code: 'unknown_error' },
        level: 'warn',
      },
      {
        name: 'a code that is not a string is logged as unknown_error',
        feed: (run) => run.sawRunError({ nested: 'x' }),
        expected: { code: 'unknown_error' },
        level: 'warn',
      },
      {
        name: 'an error answer with free text as its code is logged as unknown_error',
        feed: (run) => run.sawResult(answer({ errorCode: 'Quota exceeded for user@example.com' })),
        expected: { code: 'unknown_error' },
        level: 'warn',
      },
    ]
    // The class follows the AI service's status for the code, as its own agent_turn.end line does.
    for (const [code, error_class] of [
      ['mcp_server_config_missing', 'bad_request'],
      ['AI_MODE_PLACEMENT_REFUSED', 'bad_request'],
      ['invalid_request', 'bad_request'],
      ['code_vector_scope_not_ready', 'bad_request'],
      ['rate_limit', 'rate_limited'],
      ['model_access_denied', 'forbidden'],
      ['needs_reconciliation', 'conflict'],
      ['model_timeout', 'timeout'],
      ['model_busy', 'unavailable'],
      ['server_error', 'upstream_5xx'],
    ] as const) {
      it(`a RUN_ERROR ${code} is classed ${error_class}, a failure`, () => {
        const run = new ChatStreamRun(req, makeRes())
        run.sawRunError(code)
        run.end({ kind: 'answered' })
        expect(onlyEnd().meta).to.include({ reason: 'upstream_error', outcome: 'failure', error_class })
      })
    }

    it('marks the request failed with its class when the stream failed, and only then', () => {
      const failed = runWithRequestContext({ rootId: 'r1' } as RequestContextStore, () => {
        const run = new ChatStreamRun(req, makeRes())
        run.sawRunError('mcp_server_config_missing')
        run.end({ kind: 'answered' })
        return getRequestContext()?.failure
      })
      expect(failed).to.equal('bad_request')
      const answered = runWithRequestContext({ rootId: 'r2' } as RequestContextStore, () => {
        const run = new ChatStreamRun(req, makeRes())
        run.sawResult(answer())
        run.end({ kind: 'answered' })
        return getRequestContext()?.failure
      })
      expect(answered).to.equal(undefined)
    })

    for (const c of cases) {
      it(c.name, () => {
        const run = new ChatStreamRun(req, makeRes())
        c.feed(run)
        run.end({ kind: 'answered' })
        const end = onlyEnd()
        expect(end.level).to.equal(c.level)
        expect(end.meta).to.include({ ...c.expected, event_name: 'chat_stream.end', route: 'unmatched' })
        expect(end.meta).to.not.have.property('error')
      })
    }
  })

  describe('end: failed', () => {
    const openFailing = async (run: ChatStreamRun, error: Error): Promise<void> => {
      await run.open(() => Promise.reject(error)).catch(() => undefined)
    }

    it("the open's 402 is the call line's to report: INFO upstream_error, not rejected", async () => {
      const run = new ChatStreamRun(req, makeRes())
      const error = new PaymentRequiredError('Quota exceeded')
      await openFailing(run, error)
      run.end({ kind: 'failed', error })
      expect(onlyEnd().level).to.equal('info')
      expect(onlyEnd().meta).to.include({ reason: 'upstream_error', outcome: 'failure', error_class: 'bad_request' })
      expect(onlyEnd().meta).to.not.have.property('error')
    })

    it("the open's answered 5xx is INFO upstream_error with its class", async () => {
      const run = new ChatStreamRun(req, makeRes())
      const error = refused(500)
      await openFailing(run, error)
      run.end({ kind: 'failed', error })
      expect(onlyEnd().level).to.equal('info')
      expect(onlyEnd().meta).to.include({ reason: 'upstream_error', error_class: 'upstream_5xx' })
    })

    it('a stream error classed unavailable is INFO upstream_error', () => {
      const run = new ChatStreamRun(req, makeRes())
      run.end({ kind: 'failed', error: unavailable(), fromStream: true })
      expect(onlyEnd().level).to.equal('info')
      expect(onlyEnd().meta).to.include({ reason: 'upstream_error', error_class: 'unavailable' })
    })

    it('a stream cut before its last chunk (a parser error with no code) is INFO upstream_error', () => {
      const run = new ChatStreamRun(req, makeRes())
      const cause = Object.assign(new Error('Response does not match the HTTP/1.1 protocol (Invalid EOF state)'), {
        name: 'HTTPParserError',
      })
      run.end({ kind: 'failed', error: Object.assign(new TypeError('terminated'), { cause }), fromStream: true })
      expect(onlyEnd().level).to.equal('info')
      expect(onlyEnd().meta).to.include({ reason: 'upstream_error', error_class: 'unavailable' })
      expect(onlyEnd().meta).to.not.have.property('error')
    })

    it("the open's own failure (class internal) is ERROR internal_error with the error", async () => {
      const run = new ChatStreamRun(req, makeRes())
      const error = new InternalServerError('Blocked URL')
      await openFailing(run, error)
      run.end({ kind: 'failed', error })
      const end = onlyEnd()
      expect(end.level).to.equal('error')
      expect(end.meta).to.include({ reason: 'internal_error', error_class: 'internal', error_type: 'InternalServerError' })
      expect(end.meta.error).to.equal(error)
    })

    it('a stream error classed misconfigured is ERROR internal_error', () => {
      sinon.stub(errorClass, 'classifyError').returns('misconfigured')
      sinon.stub(errorClass, 'classifyRequestError').returns('misconfigured')
      const run = new ChatStreamRun(req, makeRes())
      const error = new Error('no AI backend configured')
      run.end({ kind: 'failed', error, fromStream: true })
      expect(onlyEnd().level).to.equal('error')
      expect(onlyEnd().meta).to.include({ reason: 'internal_error', error_class: 'misconfigured' })
    })

    it("a refused connection that is not the open's (our database) is ERROR internal_error", async () => {
      const run = new ChatStreamRun(req, makeRes())
      await openFailing(run, refused(500))
      const error = Object.assign(new Error('connect ECONNREFUSED 127.0.0.1:27017'), { cause: { code: 'ECONNREFUSED' } })
      run.end({ kind: 'failed', error })
      expect(onlyEnd().level).to.equal('error')
      expect(onlyEnd().meta).to.include({ reason: 'internal_error', error_class: 'internal', error_type: 'Error' })
    })

    for (const [error, errorClassName] of [
      [new NotFoundError('Conversation not found'), 'not_found'],
      [new BadRequestError('Can only regenerate the last message'), 'bad_request'],
    ] as const) {
      it(`our own ${error.name} is WARN rejected with its type and no error`, () => {
        const run = new ChatStreamRun(req, makeRes())
        run.end({ kind: 'failed', error })
        const end = onlyEnd()
        expect(end.level).to.equal('warn')
        expect(end.meta).to.include({ reason: 'rejected', outcome: 'failure', error_class: errorClassName, error_type: error.name })
        expect(end.meta).to.not.have.property('error')
      })
    }

    /** The class the request is marked failed with, when the stream ends with `error`. */
    const markedAs = (error: Error, headersSent: boolean): string | undefined =>
      runWithRequestContext({ rootId: 'r1' } as RequestContextStore, () => {
        const run = new ChatStreamRun(req, Object.assign(makeRes(), { headersSent }))
        run.end({ kind: 'failed', error })
        return getRequestContext()?.failure
      })

    it('a refusal answered with its own status does not mark the request failed; its line stays', () => {
      expect(markedAs(new TooManyRequestsError('Too many requests'), false)).to.equal(undefined)
      expect(onlyEnd().level).to.equal('warn')
      expect(onlyEnd().meta).to.include({ reason: 'rejected', outcome: 'failure', error_class: 'rate_limited' })
    })

    it('a refusal inside a started stream marks the request failed: its status says 200', () => {
      expect(markedAs(new TooManyRequestsError('Too many requests'), true)).to.equal('rate_limited')
    })

    it('our own failure marks the request failed before and after the head', () => {
      expect(markedAs(new Error('boom'), false)).to.equal('internal')
      expect(markedAs(new Error('boom'), true)).to.equal('internal')
    })

    it('a run whose lease a removal or Stop cleared is INFO fenced, not an internal error (L6 P6)', () => {
      const run = new ChatStreamRun(req, makeRes())
      run.end({ kind: 'failed', error: new LeaseLostError('run-1') })
      expect(onlyEnd().level).to.equal('info')
      expect(onlyEnd().meta).to.include({ reason: 'fenced', outcome: 'partial' })
      expect(onlyEnd().meta).to.not.have.property('error_class')
    })

    it('a thrown non-error is ERROR internal_error without a type', () => {
      const run = new ChatStreamRun(req, makeRes())
      run.end({ kind: 'failed', error: 'boom' })
      expect(onlyEnd().level).to.equal('error')
      expect(onlyEnd().meta).to.include({ reason: 'internal_error', error_class: 'internal' })
      expect(onlyEnd().meta.error_type).to.equal(undefined)
    })
  })

  describe('end: abandoned, client left, once', () => {
    it('the cap is WARN client_disconnect partial detached_cap', () => {
      const run = new ChatStreamRun(req, makeRes())
      run.end({ kind: 'abandoned' })
      expect(onlyEnd().level).to.equal('warn')
      expect(onlyEnd().meta).to.include({ reason: 'client_disconnect', outcome: 'partial', code: 'detached_cap' })
    })

    it('a browser that left before the response ended makes the reason client_disconnect, the rest stays', () => {
      const res = makeRes()
      const run = new ChatStreamRun(req, res)
      run.sawRunError('llm_config')
      res.emit('close')
      run.end({ kind: 'answered' })
      expect(onlyEnd().level).to.equal('warn')
      expect(onlyEnd().meta).to.include({ reason: 'client_disconnect', outcome: 'failure', code: 'llm_config' })
    })

    it('a browser that left before the run was made (its close already fired) makes the reason client_disconnect', () => {
      const res = Object.assign(makeRes(), { destroyed: true })
      const run = new ChatStreamRun(req, res)
      run.sawResult(answer())
      run.end({ kind: 'answered' })
      expect(onlyEnd().meta.reason).to.equal('client_disconnect')
    })

    it('a close after the response ended is not the client leaving', () => {
      const res = makeRes()
      const run = new ChatStreamRun(req, res)
      run.sawResult(answer())
      res.writableEnded = true
      res.emit('close')
      run.end({ kind: 'answered' })
      expect(onlyEnd().meta.reason).to.equal('completed')
    })

    it('writes once: a second end of any kind writes nothing', () => {
      const run = new ChatStreamRun(req, makeRes())
      const later: StreamEnd[] = [{ kind: 'answered' }, { kind: 'failed', error: new Error('late') }, { kind: 'abandoned' }]
      run.end({ kind: 'abandoned' })
      for (const how of later) run.end(how)
      expect(ends()).to.have.length(1)
    })

    it('never throws when the logger throws', () => {
      ;(Logger.prototype.warn as sinon.SinonStub).throws(new Error('transport down'))
      const run = new ChatStreamRun(req, makeRes())
      expect(() => run.end({ kind: 'answered' })).to.not.throw()
    })
  })

  describe('open', () => {
    it('returns what the start returns', async () => {
      const run = new ChatStreamRun(req, makeRes())
      expect(await run.open(() => Promise.resolve('stream'))).to.equal('stream')
    })

    it('rethrows the same error', async () => {
      const run = new ChatStreamRun(req, makeRes())
      const error = new Error('refused')
      let caught: unknown
      await run.open(() => Promise.reject(error)).catch((e: unknown) => {
        caught = e
      })
      expect(caught).to.equal(error)
    })
  })

  describe('bind', () => {
    it('binds only the ids given', () => {
      const store: RequestContextStore = { rootId: 'rq-1', logFields: {} }
      runWithRequestContext(store, () => {
        new ChatStreamRun(req, makeRes()).bind({ conversationId: '65f0c0ffee0000000000abcd' })
      })
      expect(store.logFields).to.deep.equal({ conversation_id: '65f0c0ffee0000000000abcd' })
    })

    it('binds the agent too', () => {
      const store: RequestContextStore = { rootId: 'rq-2', logFields: {} }
      runWithRequestContext(store, () => {
        new ChatStreamRun(req, makeRes()).bind({ conversationId: 'c1', agentKey: 'agent-1' })
      })
      expect(store.logFields).to.deep.equal({ conversation_id: 'c1', agent_id: 'agent-1' })
    })

    it('is a no-op outside a request', () => {
      expect(getRequestContext()).to.equal(undefined)
      expect(() => new ChatStreamRun(req, makeRes()).bind({ conversationId: 'c1' })).to.not.throw()
    })
  })

  describe('logBadFrame', () => {
    it('logs the frame type and its size in bytes, never its data', () => {
      const dataLine = '{"answer": "secret é'
      logBadFrame('RUN_FINISHED', dataLine)
      expect(recs).to.deep.equal([
        {
          level: 'warn',
          message: 'chat_stream.bad_frame',
          meta: { frame: 'RUN_FINISHED', bytes: Buffer.byteLength(dataLine), event_name: 'chat_stream.bad_frame' },
        },
      ])
    })

    it('logs a bad CUSTOM frame at DEBUG: it changes no outcome', () => {
      logBadFrame('CUSTOM', '{')
      expect(recs.map((r) => r.level)).to.deep.equal(['debug'])
    })
  })

  describe('safeCode', () => {
    it('logs an upper snake-case refusal code in lower case instead of losing it', () => {
      expect(safeCode('AI_MODE_AGENTS_OFF')).to.equal('ai_mode_agents_off')
      expect(safeCode('AI_MODE_PLACEMENT_REFUSED')).to.equal('ai_mode_placement_refused')
      expect(safeCode('answer_cut_off_cpu')).to.equal('answer_cut_off_cpu')
    })

    it('never logs free text, mixed case or a sentence', () => {
      for (const text of ['Ai_Mode', 'two words', 'sk-abc', 'http://x', 'A'.repeat(65), 42, undefined]) {
        expect(safeCode(text)).to.equal('unknown_error')
      }
    })
  })
})
