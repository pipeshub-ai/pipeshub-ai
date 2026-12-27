import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { conversationExtensions } from '../../../../src/modules/enterprise_search/services/conversation/conversation-extensions'
import { CHAT_ERROR_MESSAGES } from '../../../../src/modules/enterprise_search/utils/chat-error-messages'
import { resetActiveRunsForTests, stopAllRuns } from '../../../../src/modules/enterprise_search/utils/active-runs'
import {
  DEFAULT_RUN_LIMITS,
  RunLimit,
  RunWatchdog,
} from '../../../../src/modules/enterprise_search/utils/turn-stream'
import { settle } from '../controller/chat-test-harness'
import { appConfig, delta, finalAnswer, flows, startStream, asOwnerRequest, overFailure } from '../controller/streaming-flows'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'

const frame = (type: string, fields: Record<string, unknown> = {}): string =>
  `event: ${type}\ndata: ${JSON.stringify({ type, ...fields })}\n\n`

/** The limit an edition may set (its `TurnStreamExtension.runLimits`): a minute without a byte. None by default. */
const SILENCE = { silenceMs: 60_000 }

/** The turn extension, setting `limits` on every stream. */
const withLimits = (limits: Record<string, number | undefined>, extra: Record<string, unknown> = {}): sinon.SinonStub =>
  sinon.stub(conversationExtensions().turns, 'streamFor').returns({
    respondingAgentView: () => Promise.resolve(undefined),
    runLimits: () => limits,
    ...extra,
  } as never)

const streamSignal = (): AbortSignal | undefined => {
  const call = (globalThis.fetch as unknown as sinon.SinonStub)
    .getCalls()
    .find((c) => /\/stream$/.test(String(c.args[0])))
  return (call?.args[1] as RequestInit | undefined)?.signal ?? undefined
}

describe('run limits', () => {
  beforeEach(() => registerAppUpstreams(appConfig))
  afterEach(() => registerUpstreams({}))
  let clock: sinon.SinonFakeTimers

  beforeEach(() => {
    resetActiveRunsForTests()
    clock = sinon.useFakeTimers({ now: Date.parse('2026-10-16T10:00:00Z'), toFake: ['setInterval', 'clearInterval', 'Date'] })
  })

  afterEach(() => {
    clock.restore()
    resetActiveRunsForTests()
    sinon.restore()
  })

  describe('RunWatchdog', () => {
    const watch = (limits: Record<string, number | undefined> = SILENCE) => {
      const breaches: RunLimit[] = []
      const watchdog = new RunWatchdog(limits, (limit) => breaches.push(limit))
      return { watchdog, breaches }
    }
    const LEASED = { silenceMs: 60_000, idleMs: 300_000, toolIdleMs: 660_000, maxMs: 900_000 }

    it('sets no limit by default: a run lasts until the AI backend ends it, as on main', () => {
      expect(DEFAULT_RUN_LIMITS).to.deep.equal({})
    })

    it('with a silence limit, ends a stream with no bytes for 60 s, checked every 5 s; any byte starts the minute again', () => {
      const { watchdog, breaches } = watch()
      clock.tick(55_000)
      watchdog.onChunk(frame('HEARTBEAT'))
      clock.tick(55_000)
      expect(breaches).to.deep.equal([])
      clock.tick(5_000)
      expect(breaches).to.deep.equal(['silence'])
      clock.tick(120_000)
      expect(breaches, 'once').to.deep.equal(['silence'])
    })

    it('without an idle limit, heartbeats keep a quiet stream alive', () => {
      const { watchdog, breaches } = watch()
      for (let i = 0; i < 60; i += 1) {
        clock.tick(15_000)
        watchdog.onChunk(frame('HEARTBEAT'))
      }
      expect(breaches).to.deep.equal([])
      watchdog.stop()
    })

    it('with an idle limit, heartbeats do not count as progress', () => {
      const { watchdog, breaches } = watch({ ...LEASED, maxMs: undefined })
      watchdog.onChunk(frame('TEXT_MESSAGE_CONTENT', delta('Thinking')))
      for (let i = 0; i < 19; i += 1) {
        clock.tick(15_000)
        watchdog.onChunk(frame('HEARTBEAT'))
      }
      expect(breaches).to.deep.equal([])
      clock.tick(15_000)
      expect(breaches).to.deep.equal(['idle'])
    })

    it('a 10-minute tool call is not cut: an open call waits up to the tool limit, and its end restores the idle limit', () => {
      const { watchdog, breaches } = watch({ ...LEASED, maxMs: undefined })
      // A frame split across chunks is read once.
      const start = frame('TOOL_CALL_START', { toolCallId: 't1', toolCallName: 'mcp_search' })
      watchdog.onChunk(start.slice(0, 20))
      watchdog.onChunk(start.slice(20))
      for (let i = 0; i < 40; i += 1) {
        clock.tick(15_000)
        watchdog.onChunk(frame('HEARTBEAT'))
      }
      expect(breaches, '600 s with only heartbeats while the call is open').to.deep.equal([])
      watchdog.onChunk(frame('TOOL_CALL_END', { toolCallId: 't1' }) + frame('TOOL_CALL_RESULT', { toolCallId: 't1' }))
      for (let i = 0; i < 19; i += 1) {
        clock.tick(15_000)
        watchdog.onChunk(frame('HEARTBEAT'))
      }
      expect(breaches).to.deep.equal([])
      clock.tick(15_000)
      expect(breaches).to.deep.equal(['idle'])
    })

    it('a tool call that never ends still meets the tool limit', () => {
      const { watchdog, breaches } = watch({ ...LEASED, maxMs: undefined })
      watchdog.onChunk(frame('TOOL_CALL_START', { toolCallId: 't1' }))
      for (let i = 0; i < 44; i += 1) {
        clock.tick(15_000)
        watchdog.onChunk(frame('HEARTBEAT'))
      }
      expect(breaches).to.deep.equal(['idle'])
    })

    it('the maximum ends a run that keeps progressing', () => {
      const { watchdog, breaches } = watch(LEASED)
      for (let i = 0; i < 179; i += 1) {
        clock.tick(5_000)
        watchdog.onChunk(frame('TEXT_MESSAGE_CONTENT', delta('.')))
      }
      expect(breaches).to.deep.equal([])
      clock.tick(5_000)
      expect(breaches).to.deep.equal(['max'])
    })

    it('stops checking once stopped', () => {
      const { watchdog, breaches } = watch()
      watchdog.stop()
      clock.tick(600_000)
      expect(breaches).to.deep.equal([])
    })
  })

  for (const flow of flows) {
    describe(flow.name, () => {
      it('by default, a run with no byte for forty minutes is not ended, as on main', async () => {
        const run = await startStream(flow)
        run.ai.send('TEXT_MESSAGE_CONTENT', delta('Still '))
        await settle()
        asOwnerRequest(() => clock.tick(40 * 60_000))
        await settle(20)

        expect(run.res.writableEnded).to.equal(false)
        expect(run.res.eventsOf('RUN_ERROR')).to.deep.equal([])
        run.ai.send('RUN_FINISHED', finalAnswer('Still here.'))
        run.ai.finish()
        await run.res.ended
        expect(run.answer()?.content).to.equal('Still here.')
      })

      it('with a silence limit, ends a run whose AI service fell silent: the browser gets a timeout, what streamed is kept, the AI service is cancelled', async () => {
        withLimits(SILENCE)
        const run = await startStream(overFailure(flow))
        run.ai.send('TEXT_MESSAGE_CONTENT', delta('Three '))
        await settle()

        asOwnerRequest(() => clock.tick(55_000))
        await settle()
        expect(run.res.writableEnded).to.equal(false)
        asOwnerRequest(() => clock.tick(5_000))
        await settle(20)

        expect(run.res.eventsOf('RUN_ERROR').map((e) => [e.data.code, e.data.message])).to.deep.equal([
          ['timeout', CHAT_ERROR_MESSAGES.timedOut],
        ])
        expect(run.res.writableEnded).to.equal(true)
        expect(run.answer()).to.include({ content: 'Three ', status: 'stopped' })
        expect(run.conversation().status).to.equal('Stopped')
        expect(streamSignal()?.aborted).to.equal(true)
        expect(await stopAllRuns(1_000), 'the ended run is no longer tracked').to.equal(0)
      })

      it('records an error when a run that timed out had no text', async () => {
        withLimits(SILENCE)
        const run = await startStream(overFailure(flow))
        asOwnerRequest(() => clock.tick(60_000))
        await settle(20)

        expect(run.res.eventsOf('RUN_ERROR').map((e) => e.data.code)).to.deep.equal(['timeout'])
        expect(run.answer()).to.include({ messageType: 'error', content: CHAT_ERROR_MESSAGES.timedOut })
        expect(run.conversation().status).to.equal('Failed')
      })

      it('keeps a run going on heartbeats alone without a lease, and saves it when it finishes', async () => {
        const run = await startStream(flow)
        for (let i = 0; i < 40; i += 1) {
          asOwnerRequest(() => clock.tick(15_000))
          run.ai.send('HEARTBEAT')
          await settle()
        }
        run.ai.send('RUN_FINISHED', finalAnswer('Ten minutes later.'))
        run.ai.finish()
        await run.res.ended

        expect(run.res.eventsOf('RUN_ERROR')).to.deep.equal([])
        expect(run.answer()?.content).to.equal('Ten minutes later.')
      })

      it("saves what streamed through the answer hooks' redactStopped, and never through prepare", async () => {
        const prepare = sinon.stub().rejects(new Error('a stopped run gets no prepare'))
        const redactStopped = sinon.stub().callsFake((text: string, parts?: unknown[]) => ({
          text: text.replace('secret', '@Bea'),
          parts,
        }))
        withLimits(SILENCE, { answer: { observe: () => undefined, prepare, stored: sinon.stub().resolves(), redactStopped } })
        const run = await startStream(overFailure(flow))
        run.ai.send('TEXT_MESSAGE_CONTENT', delta('Ask secret'))
        await settle()
        asOwnerRequest(() => clock.tick(60_000))
        await settle(20)

        expect(redactStopped.calledOnce).to.equal(true)
        expect(prepare.called).to.equal(false)
        expect(run.answer()).to.include({ content: 'Ask @Bea', status: 'stopped' })
      })

      it('ends the run on the limits its turn extension sets', async () => {
        const runLimits = sinon.stub().returns({ silenceMs: 60_000, idleMs: 30_000 })
        sinon.stub(conversationExtensions().turns, 'streamFor').returns({
          respondingAgentView: () => Promise.resolve(undefined),
          runLimits,
        })
        const run = await startStream(overFailure(flow))
        run.ai.send('TEXT_MESSAGE_CONTENT', delta('Partly'))
        await settle()
        asOwnerRequest(() => clock.tick(15_000))
        run.ai.send('HEARTBEAT')
        await settle()
        expect(run.res.writableEnded).to.equal(false)
        asOwnerRequest(() => clock.tick(15_000))
        await settle(20)

        expect(runLimits.calledOnce).to.equal(true)
        expect(String(runLimits.firstCall.args[1]._id)).to.equal(String(run.conversation()._id))
        expect(run.res.eventsOf('RUN_ERROR').map((e) => e.data.code)).to.deep.equal(['timeout'])
        expect(run.answer()).to.include({ content: 'Partly', status: 'stopped' })
      })

      it('saves an answer that arrived before the AI service went silent', async () => {
        withLimits(SILENCE)
        const run = await startStream(flow)
        run.ai.send('RUN_FINISHED', finalAnswer('Done, then silence.'))
        await settle()
        asOwnerRequest(() => clock.tick(60_000))
        await settle(20)

        expect(run.res.eventsOf('RUN_ERROR')).to.deep.equal([])
        expect(run.res.eventsOf('RUN_FINISHED')).to.have.length(1)
        expect(run.answer()?.content).to.equal('Done, then silence.')
        expect(run.answer()?.status).to.not.equal('stopped')
      })
    })
  }

})
