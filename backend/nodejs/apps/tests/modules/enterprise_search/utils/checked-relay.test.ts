import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { resetActiveRunsForTests } from '../../../../src/modules/enterprise_search/utils/active-runs'
import { CheckedRelay } from '../../../../src/modules/enterprise_search/utils/checked-relay'
import { getConversationRepository } from '../../../../src/libs/repositories/conversation'
import { LiveSources } from '../../../../src/modules/agent-harness/projection/live-sources'
import { OwnerRecords } from '../../../../src/modules/agent-harness/projection/owner-records'
import { Logger } from '../../../../src/libs/services/logger.service'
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
      // The closing state asks about every source again and counts none as confirmed until that is answered, so the
      // frame still waiting before it shows places too.
      expect(citationsOf(run.res)).to.deep.equal([[KEPT], [placeOf(1), placeOf(2)]])
      expect(closingState(run.res).citations).to.deep.equal([placeOf(1), placeOf(2)])
      expect(run.res.eventsOf('TEXT_MESSAGE_CONTENT').map((e) => e.data.delta)).to.deep.equal(['Bo', 'th.'])
    }).timeout(30000)

    it(`${flow.name}: what the asker brought is asked about for them, also as a service agent read it`, async () => {
      open = []
      const run = await start(flow)
      sinon.stub(getConversationRepository(), 'listMessages').resolves([
        { dto: { messageType: 'user_query', seq: 1, attachments: [{ recordId: 'lost' }] } },
      ] as never)
      run.ai.send('STATE_DELTA', numbered('Both.', [KEPT, LOST], { asAgent: true }))
      await settle(20)
      expect(asked).to.deep.equal([['lost']])
      expect(citationsOf(run.res)).to.deep.equal([[KEPT, placeOf(2)]])
      run.ai.send('RUN_FINISHED', finalAnswer('Both.'))
      run.ai.finish()
      await run.res.ended
    })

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

    it(`${flow.name}: a frame in the middle that can't be made is left out, and those after it go`, async () => {
      const run = await start(flow)
      const made = sinon.stub(OwnerRecords.prototype, 'citations').callThrough()
      made.onFirstCall().throws(new Error('TEXT-lost'))
      run.ai.send('STATE_DELTA', numbered('Bo', [KEPT, LOST]))
      run.ai.send('TEXT_MESSAGE_CONTENT', delta('Both.'))
      run.ai.send('STATE_DELTA', numbered('Both.', [KEPT]))
      run.ai.send('STATE_SNAPSHOT', closing([KEPT]))
      run.ai.send('RUN_FINISHED', finalAnswer('Both.'))
      run.ai.finish()
      await run.res.ended
      expect(citationsOf(run.res)).to.deep.equal([[KEPT]])
      expect(run.res.eventsOf('TEXT_MESSAGE_CONTENT').map((e) => e.data.delta)).to.deep.equal(['Both.'])
      expect(closingState(run.res).citations).to.deep.equal([KEPT])
      expect(run.res.eventsOf('RUN_FINISHED')).to.have.length(1)
      expect(run.res.body).to.not.include('TEXT-lost')
    }).timeout(10000)

    it(`${flow.name}: with a closing state that can't be made the stream still ends with the saved answer`, async () => {
      const run = await start(flow)
      run.ai.send('TEXT_MESSAGE_CONTENT', delta('Both.'))
      await settle(20)
      const made = sinon.stub(OwnerRecords.prototype, 'citations').callThrough()
      made.onFirstCall().throws(new Error('TEXT-lost'))
      // The end is there before the closing state is made, so it waits for it.
      delayMs = 300
      run.ai.send('STATE_SNAPSHOT', closing([KEPT, LOST]))
      run.ai.send('RUN_FINISHED', finalAnswer('Both.'))
      run.ai.finish()
      await run.res.ended
      expect(run.res.eventsOf('STATE_SNAPSHOT')).to.deep.equal([])
      expect(run.res.events().at(-1)?.event).to.equal('RUN_FINISHED')
      const { conversation } = run.res.eventsOf('RUN_FINISHED')[0]!.data.result as { conversation: { messages: Array<{ messageType: string; content: string }> } }
      expect(conversation.messages.filter((m) => m.messageType === 'bot_response').at(-1)?.content).to.equal('Both.')
    }).timeout(10000)
  }

  const unreadable = {
    'cut short': 'event: STATE_DELTA\ndata: {"delta":[{"path":"/citations","value":[{"content":"TEXT-lost"\n\n',
    'a closing state cut short': 'event: STATE_SNAPSHOT\ndata: {"snapshot":{"citations":[{"content":"TEXT-lost"\n\n',
    'without a list of sources': 'event: STATE_DELTA\ndata: {"delta":[{"path":"/citations","value":{"a":{"content":"TEXT-lost"}}}]}\n\n',
    'a closing state without a list of sources': 'event: STATE_SNAPSHOT\ndata: {"snapshot":{"final":true,"citations":{"a":{"content":"TEXT-lost"}}}}\n\n',
  }
  for (const [name, frame] of Object.entries(unreadable)) {
    it(`a frame that names sources and can't be read is left out, the rest goes: ${name}`, async () => {
      const warned = sinon.stub(Logger.prototype, 'warn')
      const word = (text: string) => `event: TEXT_MESSAGE_CONTENT\ndata: {"delta":"${text}"}\n\n`
      const written: string[] = []
      const relay = new CheckedRelay((text) => written.push(text), new LiveSources((ids) => Promise.resolve(new Set(ids)), () => Promise.resolve(new Set())))
      relay.send(word('Bo') + frame + word('th.'), { read: undefined, asAgent: false })
      const ended = sinon.spy()
      relay.after(ended)
      await relay.written()
      expect(written.join('')).to.equal(word('Bo') + word('th.'))
      expect(ended.callCount).to.equal(1)
      expect(warned.callCount).to.equal(1)
      expect(JSON.stringify(warned.args)).to.match(/SyntaxError|TypeError/).and.not.include('TEXT-lost')
    })
  }

  // The AI backend names the sources of the answer only when they change: a copy without them has those before it.
  const said = { read: undefined, asAgent: false }
  const nothingBrought = () => Promise.resolve(new Set<string>())
  const copy = (answer: string, citations?: unknown[]) => {
    const { delta } = numbered(answer, citations ?? [])
    return `event: STATE_DELTA\ndata: ${JSON.stringify({ delta: citations ? delta : delta.slice(1) })}\n\n`
  }
  const sourcesIn = (frames: string[]) =>
    frames.map((frame) => (JSON.parse(frame.split('\ndata: ')[1]!) as { delta: Array<{ path: string; value: unknown }> }).delta.find((op) => op.path === '/citations')?.value)

  it('a source confirmed after its frame went out is in the next copy, though the AI backend does not name it again', async () => {
    let confirm!: (open: Set<string>) => void
    const frames: string[] = []
    const relay = new CheckedRelay((text) => frames.push(text), new LiveSources(() => new Promise((resolve) => { confirm = resolve }), nothingBrought))
    relay.send(copy('Bo', [KEPT]), said)
    await relay.written()
    confirm(new Set(['kept']))
    await wait(5)
    relay.send(copy('Both'), said)
    relay.send(copy('Both.'), said)
    await relay.written()
    expect(sourcesIn(frames)).to.deep.equal([[placeOf(1)], [KEPT], undefined])
    expect(frames[2]).to.equal(copy('Both.'))
  })

  it('a source closed as the answer is written is taken out of it, though the AI backend does not name it again', async () => {
    let now = 0
    let can = ['kept', 'lost']
    const frames: string[] = []
    const relay = new CheckedRelay(
      (text) => frames.push(text),
      new LiveSources((ids) => Promise.resolve(new Set(ids.filter((id) => can.includes(id)))), nothingBrought, () => now),
    )
    relay.send(copy('B', [KEPT, LOST]), said)
    await relay.written()
    relay.send(copy('Bo'), said)
    can = ['kept']
    now = 5000
    relay.send(copy('Both'), said)
    await wait(5)
    relay.send(copy('Both.'), said)
    await relay.written()
    expect(sourcesIn(frames)).to.deep.equal([[KEPT, LOST], undefined, undefined, [KEPT, placeOf(2)]])
  })
})
