import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { resetActiveRunsForTests } from '../../../../src/modules/enterprise_search/utils/active-runs'
import { accessCheckBreakers } from '../../../../src/modules/enterprise_search/utils/access-check-breaker'
import { appConfig, delta, finalAnswer, flows, RUN, startStream } from '../controller/streaming-flows'
import { conversationExtensions } from '../../../../src/modules/enterprise_search/services/conversation/conversation-extensions'
import type { TurnStreamExtension } from '../../../../src/modules/enterprise_search/services/conversation/turn/turn-extension'
import { DEFAULT_RUN_LIMITS } from '../../../../src/modules/enterprise_search/utils/turn-stream'
import { settle, type FakeSSEResponse } from '../controller/chat-test-harness'

const cite = (recordId: string, chunkIndex: number) => ({
  content: `TEXT-${recordId}`,
  chunkIndex,
  citationType: 'vectordb|document',
  metadata: { recordId, recordName: `NAME-${recordId}` },
})
const KEPT = cite('kept', 1)
const LOST = cite('lost', 2)
const placeOf = (chunkIndex: number) => ({ chunkIndex, unavailable: true })

/** The AI backend's numbered copy of the answer so far. */
const numbered = (answer: string, citations: unknown[], extra: Record<string, unknown> = {}) => ({
  runId: RUN,
  delta: [
    { op: 'replace', path: '/citations', value: citations },
    { op: 'replace', path: '/normalizedAnswer', value: answer },
  ] as Array<{ op: string; path: string; value: unknown }>,
  ...extra,
})
const closing = (citations: unknown[], extra: Record<string, unknown> = {}) => ({
  runId: RUN,
  snapshot: { final: true, answer: 'Both.', citations, parts: [{ type: 'tool', toolCallId: 'c1', resultSummary: 'TEXT-step' }] },
  sourcesRead: { recordIds: ['kept', 'lost'], complete: true },
  ...extra,
})
const citationsOf = (res: FakeSSEResponse) =>
  res.eventsOf('STATE_DELTA').map((e) => (e.data.delta as Array<Record<string, unknown>>).find((op) => op.path === '/citations')?.value)
const closingState = (res: FakeSSEResponse) => res.eventsOf('STATE_SNAPSHOT').at(-1)?.data.snapshot as Record<string, unknown>

describe('the sources a running answer names to its asker', () => {
  /** What the asker can open now, or the status of a check that fails. */
  let open: string[] | number
  let asked: string[][]
  /** How long a check takes. */
  let delayMs: number
  const wait = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms))

  beforeEach(() => {
    registerAppUpstreams(appConfig)
    resetActiveRunsForTests()
    accessCheckBreakers.reset()
    open = ['kept', 'lost']
    asked = []
    delayMs = 0
  })
  afterEach(() => {
    registerUpstreams({})
    resetActiveRunsForTests()
    accessCheckBreakers.reset()
    sinon.restore()
  })

  const start = async (flow: (typeof flows)[number]) => {
    const run = await startStream(flow, undefined, (ai) => {
      ai.replyWith(/\/chat\/records\/access/, ({ body }) => {
        const ids = (body.recordIds as string[] | undefined) ?? []
        asked.push(ids)
        if (typeof open === 'number') return { status: open, body: {}, delayMs }
        const can = open
        return { status: 200, body: { accessible: ids.filter((id) => can.includes(id)), accessibleUrls: [], unmatchedUrls: [] }, delayMs }
      })
    })
    // What the turn asked before it streamed is not the frames' doing.
    asked = []
    return run
  }

  for (const flow of flows) {
    it(`${flow.name}: a source closed to them before the answer cites it is in no frame, the closing state included; the other one is`, async () => {
      open = ['kept']
      const run = await start(flow)
      run.ai.send('TEXT_MESSAGE_CONTENT', delta('Both.'))
      run.ai.send('STATE_DELTA', numbered('Both.', [KEPT, LOST]))
      await settle(20)
      run.ai.send('STATE_SNAPSHOT', closing([KEPT, LOST]))
      run.ai.send('RUN_FINISHED', finalAnswer('Both.'))
      run.ai.finish()
      await run.res.ended
      expect(citationsOf(run.res)).to.deep.equal([[KEPT, placeOf(2)]])
      expect(closingState(run.res)).to.deep.equal({ final: true, answer: 'Both.', citations: [KEPT, placeOf(2)] })
      expect(run.res.body).to.not.match(/TEXT-lost|NAME-lost|TEXT-step|sourcesRead/)
    })

    it(`${flow.name}: the closing state asks again: what was open as the answer was written may not be any more`, async () => {
      const run = await start(flow)
      run.ai.send('STATE_DELTA', numbered('Both.', [KEPT, LOST]))
      await settle(20)
      open = ['kept']
      run.ai.send('STATE_SNAPSHOT', closing([KEPT, LOST]))
      run.ai.send('RUN_FINISHED', finalAnswer('Both.'))
      run.ai.finish()
      await run.res.ended
      expect(citationsOf(run.res)).to.deep.equal([[KEPT, LOST]])
      expect(closingState(run.res).citations).to.deep.equal([KEPT, placeOf(2)])
    })

    it(`${flow.name}: with every source open the frames go on as they came, in order, with one check for a list that repeats`, async () => {
      const run = await start(flow)
      run.ai.send('STATE_DELTA', numbered('Bo', [KEPT]))
      run.ai.send('TEXT_MESSAGE_CONTENT', delta('Bo'))
      run.ai.send('STATE_DELTA', numbered('Both', [KEPT]))
      run.ai.send('TEXT_MESSAGE_CONTENT', delta('th.'))
      run.ai.send('STATE_SNAPSHOT', closing([KEPT]))
      await settle(20)
      expect(asked).to.deep.equal([['kept'], ['kept', 'lost']])
      run.ai.send('RUN_FINISHED', finalAnswer('Both.'))
      run.ai.finish()
      await run.res.ended
      const types = ['STATE_DELTA', 'TEXT_MESSAGE_CONTENT', 'STATE_SNAPSHOT', 'RUN_FINISHED']
      expect(run.res.events().map((e) => e.event).filter((type) => types.includes(type))).to.deep.equal([
        'STATE_DELTA', 'TEXT_MESSAGE_CONTENT', 'STATE_DELTA', 'TEXT_MESSAGE_CONTENT', 'STATE_SNAPSHOT', 'RUN_FINISHED',
      ])
      expect(citationsOf(run.res)).to.deep.equal([[KEPT], [KEPT]])
      expect(closingState(run.res).parts).to.have.length(1)
      expect(run.res.writesAfterEnd).to.equal(0)
    })

    it(`${flow.name}: a check that fails leaves the places empty and the words go on`, async () => {
      const run = await start(flow)
      open = 503
      run.ai.send('STATE_DELTA', numbered('Both.', [KEPT]))
      run.ai.send('TEXT_MESSAGE_CONTENT', delta('Both.'))
      run.ai.send('RUN_FINISHED', finalAnswer('Both.'))
      run.ai.finish()
      await run.res.ended
      expect(citationsOf(run.res)).to.deep.equal([[placeOf(1)]])
      expect(run.res.eventsOf('TEXT_MESSAGE_CONTENT').map((e) => e.data.delta)).to.deep.equal(['Both.'])
    })

    it(`${flow.name}: a new source with a check of 800 ms takes nothing already shown away`, async () => {
      const run = await start(flow)
      run.ai.send('STATE_DELTA', numbered('Bo', [KEPT]))
      await settle(20)
      delayMs = 800
      run.ai.send('STATE_DELTA', numbered('Both', [KEPT, LOST]))
      run.ai.send('TEXT_MESSAGE_CONTENT', delta('Both.'))
      await wait(650)
      expect(citationsOf(run.res)).to.deep.equal([[KEPT], [KEPT, placeOf(2)]])
      await wait(400)
      run.ai.send('STATE_DELTA', numbered('Both.', [KEPT, LOST]))
      run.ai.send('RUN_FINISHED', finalAnswer('Both.'))
      run.ai.finish()
      await run.res.ended
      expect(citationsOf(run.res)).to.deep.equal([[KEPT], [KEPT, placeOf(2)], [KEPT, LOST]])
      expect(run.res.eventsOf('TEXT_MESSAGE_CONTENT').map((e) => e.data.delta)).to.deep.equal(['Both.'])
    }).timeout(10000)

    it(`${flow.name}: with a check that never answers the stream ends, each word in it once`, async () => {
      const run = await start(flow)
      run.ai.send('STATE_DELTA', numbered('Bo', [KEPT]))
      run.ai.send('TEXT_MESSAGE_CONTENT', delta('Bo'))
      await settle(20)
      delayMs = Infinity
      run.ai.send('STATE_DELTA', numbered('Both', [KEPT, LOST]))
      run.ai.send('TEXT_MESSAGE_CONTENT', delta('th.'))
      run.ai.send('STATE_SNAPSHOT', closing([KEPT, LOST]))
      run.ai.send('RUN_FINISHED', finalAnswer('Both.'))
      run.ai.finish()
      await run.res.ended
      expect(citationsOf(run.res)).to.deep.equal([[KEPT], [KEPT, placeOf(2)]])
      expect(closingState(run.res).citations).to.deep.equal([placeOf(1), placeOf(2)])
      expect(run.res.eventsOf('TEXT_MESSAGE_CONTENT').map((e) => e.data.delta)).to.deep.equal(['Bo', 'th.'])
    }).timeout(30000)

    it(`${flow.name}: what a service agent read is shown as it was found, and the frames don't say so`, async () => {
      open = []
      const run = await start(flow)
      run.ai.send('STATE_DELTA', numbered('Both.', [KEPT], { asAgent: true }))
      await settle(20)
      expect(asked).to.deep.equal([])
      expect(citationsOf(run.res)).to.deep.equal([[KEPT]])
      expect(run.res.body).to.not.include('asAgent')
      run.ai.send('RUN_FINISHED', finalAnswer('Both.'))
      run.ai.finish()
      await run.res.ended
    })

    it(`${flow.name}: the asker's other tabs are told the same sources: one closed as the answer is written is taken back at the end`, async () => {
      const told: string[][] = []
      let atEnd: string[] | undefined
      const extension: TurnStreamExtension = {
        respondingAgentView: () => Promise.resolve(undefined),
        runLimits: () => DEFAULT_RUN_LIMITS,
        liveAnswer: () => ({
          text: ({ citations }) => told.push((citations?.items ?? []).map((c) => c.metadata.recordId)),
          done: () => {
            atEnd ??= told.at(-1)
          },
        }),
      }
      sinon.stub(conversationExtensions().turns, 'streamFor').returns(extension)
      const run = await start(flow)
      const copy = numbered('Both.', [KEPT, LOST])
      copy.delta.push({ op: 'replace', path: '/rawLength', value: 5 })
      run.ai.send('TEXT_MESSAGE_CONTENT', delta('Both.'))
      run.ai.send('STATE_DELTA', copy)
      await settle(20)
      expect(told.at(-1)).to.deep.equal(['kept', 'lost'])
      open = ['kept']
      run.ai.send('STATE_SNAPSHOT', closing([KEPT, LOST]))
      run.ai.send('RUN_FINISHED', finalAnswer('Both.'))
      run.ai.finish()
      await run.res.ended
      expect(atEnd).to.deep.equal(['kept'])
    })
  }
})
