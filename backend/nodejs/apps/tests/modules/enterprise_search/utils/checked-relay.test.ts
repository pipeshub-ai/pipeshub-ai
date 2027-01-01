import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { resetActiveRunsForTests } from '../../../../src/modules/enterprise_search/utils/active-runs'
import { CheckedRelay } from '../../../../src/modules/enterprise_search/utils/checked-relay'
import { getConversationRepository } from '../../../../src/libs/repositories/conversation'
import { LiveSources, TAKE_BACK, type OwnSources } from '../../../../src/modules/agent-harness/projection/live-sources'
import { RELAYED_EVENT_FIELDS, type StreamRelay } from '../../../../src/modules/enterprise_search/utils/relay-events'
import { OwnerRecords } from '../../../../src/modules/agent-harness/projection/owner-records'
import { Logger } from '../../../../src/libs/services/logger.service'
import { accessCheckBreakers } from '../../../../src/modules/enterprise_search/utils/access-check-breaker'
import { appConfig, asOwnerRequest, delta, finalAnswer, flows, OWNER, RUN, startStream } from '../controller/streaming-flows'
import { conversationExtensions } from '../../../../src/modules/enterprise_search/services/conversation/conversation-extensions'
import type { LiveAnswerSnapshot, TurnStreamExtension } from '../../../../src/modules/enterprise_search/services/conversation/turn/turn-extension'
import { DEFAULT_RUN_LIMITS, LiveCopies, StreamedTranscript } from '../../../../src/modules/enterprise_search/utils/turn-stream'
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
    it(`${flow.name}: a source closed to them before the answer cites it: neither it nor a word after it is in a frame, the closing state included`, async () => {
      open = ['kept']
      const run = await start(flow)
      run.ai.send('TEXT_MESSAGE_CONTENT', delta('Both.'))
      run.ai.send('STATE_DELTA', numbered('Both.', [KEPT, LOST]))
      await settle(20)
      run.ai.send('STATE_SNAPSHOT', closing([KEPT, LOST]))
      run.ai.send('RUN_FINISHED', finalAnswer('Both.'))
      run.ai.finish()
      await run.res.ended
      expect(run.res.eventsOf('STATE_DELTA').map((e) => e.data.delta)).to.deep.equal([[TAKE_BACK]])
      expect(run.res.eventsOf('STATE_SNAPSHOT')).to.deep.equal([])
      expect(run.res.eventsOf('RUN_FINISHED')).to.have.length(1)
      expect(run.res.body).to.not.match(/TEXT-lost|NAME-lost|TEXT-step|sourcesRead/)
    })

    it(`${flow.name}: the closing state asks again: one lost by then leaves its place empty, and the state is not sent`, async () => {
      const run = await start(flow)
      run.ai.send('STATE_DELTA', numbered('Both.', [KEPT, LOST]))
      await settle(20)
      open = ['kept']
      run.ai.send('STATE_SNAPSHOT', closing([KEPT, LOST]))
      run.ai.send('RUN_FINISHED', finalAnswer('Both.'))
      run.ai.finish()
      await run.res.ended
      expect(citationsOf(run.res)).to.deep.equal([[KEPT, LOST], [KEPT, placeOf(2)]])
      expect(run.res.eventsOf('STATE_SNAPSHOT')).to.deep.equal([])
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

    it(`${flow.name}: no check answers before the end: no word and no source goes out, and the end is the saved answer`, async () => {
      const run = await start(flow)
      open = 503
      run.ai.send('STATE_DELTA', numbered('Both.', [KEPT]))
      run.ai.send('TEXT_MESSAGE_CONTENT', delta('Both.'))
      run.ai.send('RUN_FINISHED', finalAnswer('Both.'))
      run.ai.finish()
      await run.res.ended
      expect(citationsOf(run.res)).to.deep.equal([])
      expect(run.res.eventsOf('TEXT_MESSAGE_CONTENT')).to.deep.equal([])
      expect(run.res.eventsOf('RUN_FINISHED')).to.have.length(1)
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

    it(`${flow.name}: with a check that never answers the stream ends with the saved answer, and what waited for it is left out`, async () => {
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
      // frame still waiting before it shows places. It gets no answer itself, and is left out.
      expect(citationsOf(run.res)).to.deep.equal([[KEPT], [placeOf(1), placeOf(2)]])
      expect(run.res.eventsOf('STATE_SNAPSHOT')).to.deep.equal([])
      expect(run.res.eventsOf('TEXT_MESSAGE_CONTENT').map((e) => e.data.delta)).to.deep.equal(['Bo', 'th.'])
      expect(run.res.eventsOf('RUN_FINISHED')).to.have.length(1)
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
      // Theirs, and closed to them: the answer ends here.
      expect(run.res.eventsOf('STATE_DELTA').map((e) => e.data.delta)).to.deep.equal([[TAKE_BACK]])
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

    it(`${flow.name}: the asker's other tabs are told the same: once a source is closed as the answer is written, they have nothing of it at the end`, async () => {
      const told: LiveAnswerSnapshot[] = []
      let atEnd: LiveAnswerSnapshot | undefined
      const extension: TurnStreamExtension = {
        respondingAgentView: () => Promise.resolve(undefined),
        runLimits: () => DEFAULT_RUN_LIMITS,
        liveAnswer: () => ({
          text: (copy) => told.push(copy),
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
      expect(told.at(-1)?.citations?.items.map((c) => c.metadata.recordId)).to.deep.equal(['kept', 'lost'])
      open = ['kept']
      run.ai.send('STATE_SNAPSHOT', closing([KEPT, LOST]))
      run.ai.send('RUN_FINISHED', finalAnswer('Both.'))
      run.ai.finish()
      await run.res.ended
      expect(atEnd).to.deep.include({ answer: '', steps: [], citations: { settledLength: 0, items: [] } })
    })

    it(`${flow.name}: a copy for the asker's other tabs holds only what was sent before it, not what came while it waited`, async () => {
      const told: string[] = []
      const extension: TurnStreamExtension = {
        respondingAgentView: () => Promise.resolve(undefined),
        runLimits: () => DEFAULT_RUN_LIMITS,
        liveAnswer: () => ({ text: (copy) => told.push(JSON.stringify(copy)), done: () => undefined }),
      }
      sinon.stub(conversationExtensions().turns, 'streamFor').returns(extension)
      open = ['kept']
      const run = await start(flow)
      const reads = (toolCallId: string, recordIds: string[]) => {
        run.ai.send('TOOL_CALL_RESULT', { runId: RUN, toolCallId, content: 'Found', role: 'tool', sourcesRead: { recordIds, complete: true } })
      }
      run.ai.send('TEXT_MESSAGE_CONTENT', delta('First.'))
      await settle(20)
      delayMs = 300
      const copy = numbered('First [1].', [KEPT])
      copy.delta.push({ op: 'replace', path: '/rawLength', value: 6 })
      run.ai.send('STATE_DELTA', copy)
      await settle(20)
      // The same words become a step, then a call's inputs and more words follow from a source that is closed.
      delayMs = 900
      run.ai.send('TOOL_CALL_START', { runId: RUN, toolCallId: 'c2', toolCallName: 'search' })
      reads('c2', ['kept', 'lost'])
      run.ai.send('TOOL_CALL_ARGS', { runId: RUN, toolCallId: 'c2', argsSummary: 'MARK-input' })
      run.ai.send('TEXT_MESSAGE_CONTENT', delta('MARK-word'))
      await wait(600)
      expect(JSON.parse(told.at(-1)!)).to.deep.include({ answer: 'First [1].', steps: [] })
      await wait(700)
      expect(JSON.parse(told.at(-1)!)).to.deep.include({ answer: '', steps: [] })
      run.ai.send('RUN_FINISHED', finalAnswer('Both.'))
      run.ai.finish()
      await run.res.ended
      expect(told.join('')).to.not.include('MARK-')
    }).timeout(10000)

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
      const relay = new CheckedRelay((text) => written.push(text), new LiveSources((ids) => Promise.resolve({ open: new Set(ids), denied: new Set() })))
      relay.send(word('Bo') + frame + word('th.'), { read: undefined, readSoFar: undefined, asAgent: false })
      const ended = sinon.spy()
      relay.after(ended)
      await relay.written()
      expect(written.join('')).to.equal(word('Bo') + word('th.'))
      expect(ended.callCount).to.equal(1)
      expect(warned.callCount).to.equal(1)
      expect(JSON.stringify(warned.args)).to.match(/SyntaxError|TypeError/).and.not.include('TEXT-lost')
    })
  }

  it('a run that reads on during every check after a pause: its words go in order, each with the check asked after it came', async () => {
    const clock = sinon.useFakeTimers()
    const answers: Array<(open: boolean) => void> = []
    const sources = new LiveSources(
      (ids) => new Promise((resolve, reject) => answers.push((isUp) => { isUp ? resolve({ open: new Set(ids), denied: new Set() }) : reject(new Error('down')) })),
      () => Promise.resolve(new Set()),
    )
    const written: string[] = []
    const relay = new CheckedRelay((text) => written.push(text), sources)
    const word = (text: string) => `event: TEXT_MESSAGE_CONTENT\ndata: {"delta":"${text}"}\n\n`
    const says = (text: string, recordIds?: string[]) => {
      relay.send(word(text), { read: undefined, readSoFar: recordIds && { recordIds, complete: true }, asAgent: false })
    }
    try {
      says('a', ['r1'])
      answers.shift()!(false)
      await clock.tickAsync(0)
      expect(sources.isPaused).to.equal(true)
      says('b')
      await clock.tickAsync(5000)
      for (const [n, text] of ['c', 'd', 'e'].entries()) {
        says(text, Array.from({ length: n + 2 }, (_, i) => `r${i + 1}`))
        expect(answers).to.have.length(1)
        answers.shift()!(true)
        await clock.tickAsync(0)
        expect(written.join('')).to.equal(['a', 'b', 'c', 'd'].slice(0, n + 2).map(word).join(''))
      }
      answers.shift()!(true)
      await clock.tickAsync(0)
      expect(written.join('')).to.equal(['a', 'b', 'c', 'd', 'e'].map(word).join(''))
      expect(sources.isPaused).to.equal(false)
    } finally {
      relay.close()
      clock.restore()
    }
  })

  describe('a word from a new source that is closed, while checks overlap', () => {
    let clock: sinon.SinonFakeTimers
    let out: Array<{ ids: readonly string[]; answer: (isUp: boolean) => void }>
    let written: string[]
    let sources: LiveSources
    let relay: CheckedRelay
    const nothing = { read: undefined, readSoFar: undefined, asAgent: false }
    const says = (text: string, recordIds?: string[]) => {
      relay.send(`event: TEXT_MESSAGE_CONTENT\ndata: {"delta":"${text}"}\n\n`, { ...nothing, readSoFar: recordIds && { recordIds, complete: true } })
    }
    const answers = async (n: number, isUp = true) => {
      out.splice(n, 1)[0]!.answer(isUp)
      await clock.tickAsync(0)
    }
    const words = () => written.join('')

    beforeEach(() => {
      clock = sinon.useFakeTimers()
      out = []
      written = []
      sources = new LiveSources(
        (ids) => new Promise((resolve, reject) => out.push({ ids, answer: (isUp) => {
          if (isUp) resolve({ open: new Set(ids.filter((id) => id !== 'closed')), denied: new Set(ids.filter((id) => id === 'closed')) })
          else reject(new Error('down'))
        } })),
        () => Promise.resolve(new Set()),
      )
      relay = new CheckedRelay((text) => written.push(text), sources)
    })
    afterEach(() => {
      relay.close()
      clock.restore()
    })
    /** A pause with the clock's check of r1 out. */
    const pause = async () => {
      says('a', ['r1'])
      await answers(0, false)
      await clock.tickAsync(5000)
      expect([sources.isPaused, out.map(({ ids }) => ids)]).to.deep.equal([true, [['r1']]])
    }

    it('the final state asks afresh beside the check of a pause: that one does not let it out', async () => {
      await pause()
      says('MARK', ['r1', 'closed'])
      relay.send('event: STATE_SNAPSHOT\ndata: {"runId":"x","snapshot":{"final":true,"answer":"MARK","citations":[]}}\n\n', { ...nothing, read: { recordIds: ['r1', 'closed'], complete: true } })
      expect(out).to.have.length(2)
      await answers(0)
      expect(words()).to.include('"a"').and.not.include('MARK')
      await answers(0)
      expect([sources.lost, words().includes('MARK')]).to.deep.equal([true, false])
    })

    it('the clock asks nothing beside the check that follows one that answered, and that one does not let it out', async () => {
      await pause()
      says('b', ['r1', 'r2'])
      await clock.tickAsync(1000)
      await answers(0)
      expect(out.map(({ ids }) => ids)).to.deep.equal([['r1', 'r2']])
      says('MARK', ['r1', 'r2', 'closed'])
      await clock.tickAsync(4100)
      expect(out, 'one check at a time').to.have.length(1)
      await answers(0)
      expect(words()).to.include('"b"').and.not.include('MARK')
      await answers(0)
      expect([sources.lost, words().includes('MARK')]).to.deep.equal([true, false])
    })

    for (const [type, body] of [
      ['status', { status: 'executing', message: 'MARK' }],
      ['STEP_STARTED', { stepName: 'sub_agent:MARK' }],
      ['STEP_FINISHED', { stepName: 'sub_agent:MARK' }],
    ] as const) {
      it(`${type} can name what was read: it waits for the check as a word does`, async () => {
        const shows = (recordIds: string[]) => {
          relay.send(`event: ${type}\ndata: ${JSON.stringify(body)}\n\n`, { ...nothing, readSoFar: { recordIds, complete: true } })
        }
        says('a', ['r1'])
        await answers(0)
        shows(['r1', 'r2'])
        await clock.tickAsync(0)
        expect(words()).to.include('"a"').and.not.include('MARK')
        await answers(0)
        expect(words().split('MARK')).to.have.length(2)
        shows(['r1', 'r2', 'closed'])
        await answers(0)
        expect([sources.lost, words().split('MARK').length]).to.deep.equal([true, 2])
      })
    }

    it('a source read just before the pause: an older check that answers in it does not end it', async () => {
      says('a', ['r1'])
      void sources.refresh([], { afresh: true })
      sources.watch(['closed'])
      await answers(0, false)
      expect(sources.isPaused).to.equal(true)
      await answers(0)
      expect([sources.isPaused, out.map(({ ids }) => ids)]).to.deep.equal([true, [['r1', 'closed']]])
      await answers(0)
      expect(sources.lost).to.equal(true)
    })

    describe('and the copies for the other tabs', () => {
      let told: string[]
      let copies: LiveCopies
      /** Runs as a copy is told. */
      let meanwhile: () => void
      let content: StreamedTranscript
      const streams = (text: string, recordIds: string[]) => {
        content.feed('TEXT_MESSAGE_CONTENT', JSON.stringify({ delta: text }))
        says(text, recordIds)
        copies.tell()
      }

      beforeEach(() => {
        told = []
        meanwhile = () => undefined
        content = new StreamedTranscript()
        copies = new LiveCopies(
          { text: ({ answer }) => { told.push(answer); meanwhile() }, done: (status) => told.push(`<${status}>`) },
          content, relay, 'chat',
        )
      })

      it('the run ends while one is queued and a source is lost before it is told: they are emptied, then told the end', async () => {
        streams('MARK', ['closed'])
        copies.end('completed')
        streams('late', ['closed'])
        expect(told).to.deep.equal([])
        await answers(0)
        expect(told.join('')).to.equal('<complete>')
        expect(told.at(-1)).to.equal('<complete>')
        expect(told.slice(0, -1).every((answer) => answer === '') && told.length > 1).to.equal(true)
      })

      it('a word that comes just as one is told waits for its own check, with or without another copy due', async () => {
        for (const isDue of [false, true]) {
          told = []
          streams(`One-${isDue}. `, ['r1', `r-${isDue}`])
          if (isDue) streams('Two. ', ['r1', `r-${isDue}`])
          meanwhile = () => {
            meanwhile = () => undefined
            streams(`Three-${isDue}. `, ['r1', `r-${isDue}`, `r-late-${isDue}`])
          }
          await answers(0)
          expect(told, 'only what the first check covered').to.have.length(1)
          expect(told[0]).to.match(new RegExp(`One-${isDue}\\. $`))
          while (out.length > 0) await answers(0)
          expect(told.at(-1)).to.match(new RegExp(`Three-${isDue}\\. $`))
        }
        meanwhile = () => {
          meanwhile = () => undefined
          streams('MARK', ['r1', 'closed'])
        }
        streams('Four. ', ['r1', 'r4'])
        while (out.length > 0) await answers(0)
        expect([told.join('').includes('Four.'), told.join('').includes('MARK'), told.at(-1)]).to.deep.equal([true, false, ''])
      })
    })
  })

  // The AI backend names the sources of the answer only when they change: a copy without them has those before it.
  const said = { read: undefined, readSoFar: undefined, asAgent: false }
  const nothingBrought = () => Promise.resolve(new Set<string>())
  const copy = (answer: string, citations?: unknown[]) => {
    const { delta } = numbered(answer, citations ?? [])
    return `event: STATE_DELTA\ndata: ${JSON.stringify({ delta: citations ? delta : delta.slice(1) })}\n\n`
  }
  const sourcesIn = (frames: string[]) =>
    frames.map((frame) => (JSON.parse(frame.split('\ndata: ')[1]!) as { delta: Array<{ path: string; value: unknown }> }).delta.find((op) => op.path === '/citations')?.value)

  it('a source confirmed after its frame went out is in the next copy, though the AI backend does not name it again', async () => {
    let confirm!: (said: OwnSources) => void
    const frames: string[] = []
    const relay = new CheckedRelay((text) => frames.push(text), new LiveSources(() => new Promise((resolve) => { confirm = resolve }), nothingBrought))
    relay.send(copy('Bo', [KEPT]), said)
    await relay.written()
    confirm({ open: new Set(['kept']), denied: new Set() })
    await wait(5)
    relay.send(copy('Both'), said)
    relay.send(copy('Both.'), said)
    await relay.written()
    expect(sourcesIn(frames)).to.deep.equal([[placeOf(1)], [KEPT], undefined])
    expect(frames[2]).to.equal(copy('Both.'))
    relay.close()
  })

  it('a source closed as the answer is written is taken out of it, though the AI backend does not name it again, and no word follows', async () => {
    let now = 0
    let can = ['kept', 'lost']
    const frames: string[] = []
    const relay = new CheckedRelay(
      (text) => frames.push(text),
      new LiveSources(
        (ids) => Promise.resolve({ open: new Set(ids.filter((id) => can.includes(id))), denied: new Set(ids.filter((id) => !can.includes(id))) }),
        nothingBrought,
        () => now,
      ),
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
    expect(frames[3]).to.include(JSON.stringify(TAKE_BACK)).and.to.not.include('Both.')
  })

  it('a copy that names its sources and one that does not, both out in a pause: they go in order, the second as it came', async () => {
    const clock = sinon.useFakeTimers()
    let isDown = true
    const frames: string[] = []
    const sources = new LiveSources((ids) => (isDown ? Promise.reject(new Error('down')) : Promise.resolve({ open: new Set(ids), denied: new Set() })), nothingBrought)
    const relay = new CheckedRelay((text) => frames.push(text), sources)
    try {
      sources.watch(['r1'])
      sources.brought()
      await clock.tickAsync(0)
      expect(sources.isPaused).to.equal(true)
      relay.send(copy('Bo', [KEPT]), said)
      relay.send(copy('Both'), said)
      await clock.tickAsync(5000)
      expect(frames).to.deep.equal([])
      isDown = false
      await clock.tickAsync(20_000)
      expect(sourcesIn(frames)).to.deep.equal([[KEPT], undefined])
      expect(frames[1]).to.equal(copy('Both'))
    } finally {
      relay.close()
      clock.restore()
    }
  })
})

describe('a source of a running answer its asker can no longer open', () => {
  let clock: sinon.SinonFakeTimers
  /** What the check says: the ids that are closed, that it fails, or nothing at all. */
  let closed: string[]
  let answers: 'yes' | 'fails' | 'never'
  /** Whom `closed` is closed to. */
  let closedTo: string
  /** Records that were deleted; set, the check answers in full, as the query service does. */
  let deleted: string[] | undefined
  let asked: string[][]
  /** Who the check was made for. */
  let askers: Set<string>

  beforeEach(() => {
    registerAppUpstreams(appConfig)
    resetActiveRunsForTests()
    accessCheckBreakers.reset()
    closed = []
    closedTo = String(OWNER)
    deleted = undefined
    answers = 'yes'
    asked = []
    askers = new Set()
  })
  afterEach(() => {
    clock.restore()
    registerUpstreams({})
    resetActiveRunsForTests()
    accessCheckBreakers.reset()
    sinon.restore()
  })
  const fakeClock = () => {
    clock = sinon.useFakeTimers({ now: Date.now(), toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] })
  }

  const WORDS = ['TEXT_MESSAGE_CONTENT', 'REASONING_MESSAGE_CONTENT', 'TOOL_CALL_START', 'TOOL_CALL_ARGS', 'STATE_DELTA', 'STATE_SNAPSHOT']

  describe('on the turn\'s own stream', () => {
    const start = async (flow: (typeof flows)[number]) => {
      const run = await startStream(flow, undefined, (ai) => {
        ai.replyWith(/\/chat\/records\/access/, ({ body, headers }) => {
          const ids = (body.recordIds as string[] | undefined) ?? []
          asked.push(ids)
          const claims = JSON.parse(Buffer.from((headers.authorization ?? '').split('.')[1] ?? '', 'base64url').toString()) as { userId: string }
          askers.add(claims.userId)
          if (answers === 'fails') return { status: 503, body: {} }
          if (answers === 'never') return { status: 200, body: {}, delayMs: Number.POSITIVE_INFINITY }
          if (deleted !== undefined) {
            const gone = deleted
            const accessible = ids.filter((id) => !gone.includes(id))
            return {
              status: 200,
              body: {
                accessible,
                published: [],
                publishedUnread: [],
                names: Object.fromEntries(accessible.map((id) => [id, `NAME-${id}`])),
                accessibleUrls: [],
                unmatchedUrls: [],
                deleted: ids.filter((id) => gone.includes(id)),
                validUntil: Date.now() + 60_000,
              },
            }
          }
          return { status: 200, body: { accessible: ids.filter((id) => claims.userId !== closedTo || !closed.includes(id)), accessibleUrls: [], unmatchedUrls: [] } }
        })
      })
      asked = []
      askers.clear()
      fakeClock()
      return run
    }
    type Run = Awaited<ReturnType<typeof start>>
    const later = async (ms: number) => {
      await asOwnerRequest(() => clock.tickAsync(ms))
      await settle(20)
    }
    const reads = async (run: Run, extra: Record<string, unknown> = {}) => {
      run.ai.send('TOOL_CALL_START', { runId: RUN, toolCallId: 'c1', toolCallName: 'search' })
      run.ai.send('TOOL_CALL_RESULT', { runId: RUN, toolCallId: 'c1', content: 'Two found', role: 'tool', sourcesRead: { recordIds: ['kept', 'lost'], complete: true, ...extra } })
      await settle(20)
    }
    const speaks = async (run: Run) => {
      run.ai.send('REASONING_MESSAGE_CONTENT', { runId: RUN, messageId: 'r1', delta: 'MARK-thought' })
      run.ai.send('TOOL_CALL_START', { runId: RUN, toolCallId: 'c2', toolCallName: 'search', displayName: 'MARK-name' })
      run.ai.send('TOOL_CALL_ARGS', { runId: RUN, toolCallId: 'c2', delta: '{"q":"MARK-input"}' })
      run.ai.send('TEXT_MESSAGE_CONTENT', delta('MARK-word'))
      run.ai.send('STATE_DELTA', { runId: RUN, delta: [{ op: 'replace', path: '/normalizedAnswer', value: 'MARK-state (lost)' }] })
      run.ai.send('STATE_SNAPSHOT', { runId: RUN, snapshot: { final: true, answer: 'MARK-snapshot (lost)', citations: [] } })
      await settle(20)
    }
    const marks = (run: Run) => [...new Set(run.res.body.match(/MARK-\w+/g) ?? [])]
    const saidAll = (run: Run) => {
      expect(marks(run)).to.include.members(['MARK-thought', 'MARK-name', 'MARK-input', 'MARK-word', 'MARK-state'])
      expect(run.res.eventsOf('STATE_SNAPSHOT')).to.have.length(1)
    }
    const ends = async (run: Run) => {
      run.ai.send('RUN_FINISHED', finalAnswer('Saved.'))
      run.ai.finish()
      await later(6000)
      await run.res.ended
    }

    for (const flow of flows) {
      for (const [wait, when] of [[2400, '3 s'], [59_400, 'a minute']] as const) {
        it(`${flow.name}: read and never cited, lost 0.6 s after a check passed: not one word goes out ${when} after the result`, async () => {
          const run = await start(flow)
          await reads(run)
          await later(600)
          const atResult = [...asked]
          closed = ['lost']
          await later(wait)
          await speaks(run)
          await later(5000)
          expect(marks(run)).to.deep.equal([])
          // By itself, for the two states of the answer that repeat all of it.
          expect(run.res.eventsOf('STATE_DELTA').map((e) => e.data.delta)).to.deep.equal([[TAKE_BACK]])
          expect(run.res.eventsOf('STATE_SNAPSHOT')).to.deep.equal([])
          await ends(run)
          expect(atResult, 'one check of all of them, at the result').to.deep.equal([['kept', 'lost']])
          // The end is the saved answer, as the chat judges it.
          expect(run.res.eventsOf('RUN_FINISHED')).to.have.length(1)
          expect(run.res.body).to.include('Saved.').and.not.include('MARK-')
        })
      }

      for (const [when, before, after] of [
        ['read, then closed while another tool runs', 'lost', 'kept'],
        ['closed while the tool that reads it runs', 'kept', 'lost'],
      ] as const) {
        it(`${flow.name}: ${when}: not one word of the closing answer goes out`, async () => {
          const run = await start(flow)
          const result = async (toolCallId: string, id: string) => {
            run.ai.send('TOOL_CALL_RESULT', { runId: RUN, toolCallId, content: 'Found', role: 'tool', sourcesRead: { recordIds: [id], complete: true } })
            await settle(20)
          }
          run.ai.send('TOOL_CALL_START', { runId: RUN, toolCallId: 'c0', toolCallName: 'search' })
          await result('c0', before)
          await later(600)
          run.ai.send('TOOL_CALL_START', { runId: RUN, toolCallId: 'c1', toolCallName: 'search' })
          await later(600)
          closed = ['lost']
          await later(2000)
          await result('c1', after)
          await later(100)
          await speaks(run)
          await later(5000)
          expect(marks(run)).to.deep.equal([])
          await ends(run)
          expect(run.res.body).to.include('Saved.').and.not.include('MARK-')
        })
      }

      for (const [id, isRead] of [['lost', true], ['other', false]] as const) {
        it(`${flow.name}: a record it ${isRead ? 'read is deleted: no word more, and what it shows is taken back' : 'does not rest on is deleted: it goes on'}`, async () => {
          const run = await start(flow)
          deleted = []
          await reads(run)
          run.ai.send('TEXT_MESSAGE_CONTENT', delta('MARK-early'))
          await settle(20)
          await later(600)
          expect(marks(run)).to.deep.equal(['MARK-early'])
          deleted = [id]
          await later(5000)
          run.ai.send('TEXT_MESSAGE_CONTENT', delta('MARK-late'))
          await settle(20)
          await later(5000)
          expect(marks(run)).to.deep.equal(isRead ? ['MARK-early'] : ['MARK-early', 'MARK-late'])
          expect(run.res.eventsOf('STATE_DELTA').map((e) => e.data.delta)).to.deep.equal(isRead ? [[TAKE_BACK]] : [])
          await ends(run)
          expect(run.res.eventsOf('RUN_FINISHED')).to.have.length(1)
          expect(JSON.stringify(run.res.eventsOf('RUN_FINISHED'))).to.include('Saved.')
        })
      }

      it(`${flow.name}: nothing lost: the same words in the same order, however long the first one takes, with one more check for it`, async () => {
        const run = await start(flow)
        await reads(run)
        await later(3000)
        await speaks(run)
        expect(asked).to.have.length(3)
        expect(run.res.events().map((e) => e.event).filter((type) => WORDS.includes(type))).to.deep.equal([
          'TOOL_CALL_START', 'REASONING_MESSAGE_CONTENT', 'TOOL_CALL_START', 'TOOL_CALL_ARGS', 'TEXT_MESSAGE_CONTENT', 'STATE_DELTA', 'STATE_SNAPSHOT',
        ])
        expect(run.res.body).to.not.include('sourcesRead')
        await ends(run)
        const ids = asked.length
        await later(60_000)
        expect(asked.length, 'nothing is asked once the stream has ended').to.equal(ids)
      })

      for (const [type, what] of [['STATE_SNAPSHOT', 'a progress state'], ['NOT_FORWARDED', 'a frame that is not passed on']] as const) {
        for (const isClosed of [false, true]) {
          it(`${flow.name}: a read said only with ${what} counts for the words after it: the source is ${isClosed ? 'closed' : 'open'}`, async () => {
            const run = await start(flow)
            run.ai.send(type, { runId: RUN, snapshot: { status: 'calling_llm' }, sourcesRead: { recordIds: ['kept', 'lost'], complete: true } })
            await settle(20)
            await later(3000)
            if (isClosed) closed = ['lost']
            await speaks(run)
            await later(1000)
            expect(asked.flat()).to.include('lost')
            expect(run.res.body).to.not.include('sourcesRead').and.to.not.include('NOT_FORWARDED')
            expect(marks(run).length > 0).to.equal(!isClosed)
            expect(run.res.eventsOf('STATE_DELTA').some((e) => JSON.stringify(e.data.delta) === JSON.stringify([TAKE_BACK]))).to.equal(isClosed)
            await ends(run)
          })
        }
      }

      for (const isClosed of [false, true]) {
        it(`${flow.name}: a suggested dashboard that names a record nothing named before waits for a check of that one too: it is ${isClosed ? 'closed' : 'open'}`, async () => {
          const run = await start(flow)
          const cards = () => run.res.eventsOf('CUSTOM').filter((e) => e.data.name === 'dashboard_proposed')
          run.ai.send('TOOL_CALL_RESULT', { runId: RUN, toolCallId: 'c0', content: 'One found', role: 'tool', sourcesRead: { recordIds: ['kept'], complete: true } })
          await settle(20)
          await later(600)
          run.ai.send('TOOL_CALL_START', { runId: RUN, toolCallId: 'c1', toolCallName: 'dashboards__propose' })
          await settle(20)
          await later(3000)
          asked = []
          if (isClosed) closed = ['parent']
          const value = { proposalId: 'dpr_1', definition: { schemaVersion: 1, title: 'MARK-title' } }
          // As the tool writes it, before its call's result.
          run.ai.send('CUSTOM', { runId: RUN, name: 'dashboard_proposed', value, sourcesRead: { recordIds: ['kept', 'parent'], complete: false } })
          await settle(20)
          await later(1000)
          expect(asked[0], 'the check it waits for').to.have.members(['kept', 'parent'])
          expect(cards().map((e) => e.data)).to.deep.equal(isClosed ? [] : [{ type: 'CUSTOM', runId: RUN, name: 'dashboard_proposed', value }])
          expect(marks(run)).to.deep.equal(isClosed ? [] : ['MARK-title'])
          await ends(run)
        })
      }

      it(`${flow.name}: no check answers for the record a suggested dashboard names: it is not shown until one does`, async () => {
        const run = await start(flow)
        await reads(run)
        await later(3000)
        answers = 'never'
        run.ai.send('CUSTOM', {
          runId: RUN, name: 'dashboard_proposed', value: { proposalId: 'dpr_1', definition: { schemaVersion: 1, title: 'MARK-title' } },
          sourcesRead: { recordIds: ['kept', 'lost', 'parent'], complete: false },
        })
        await settle(20)
        await later(9000)
        expect(marks(run)).to.deep.equal([])
        answers = 'yes'
        await later(30_000)
        expect(marks(run)).to.deep.equal(['MARK-title'])
        await ends(run)
      })

      for (const [type, data] of [
        ['STATE_SNAPSHOT', { runId: RUN, snapshot: { status: 'calling_llm' } }],
        ['status', { status: 'retrying', message: 'Trying again' }],
      ] as const) {
        it(`${flow.name}: ${type} between a tool's result and the words does not use up their check`, async () => {
          const run = await start(flow)
          await reads(run)
          run.ai.send(type, data)
          await settle(20)
          expect(run.res.eventsOf(type)).to.have.length(1)
          await later(3000)
          closed = ['lost']
          await speaks(run)
          await later(1000)
          expect(marks(run)).to.deep.equal([])
          await ends(run)
        })
      }

      const progresses = async (run: Run, message: string) => {
        run.ai.send('STATE_SNAPSHOT', { runId: RUN, snapshot: { status: 'running_tool', current_tool: 'search', progress: 1, progress_message: message } })
        await settle(20)
      }

      it(`${flow.name}: a progress state with a tool's own message is held back as the words are`, async () => {
        const run = await start(flow)
        await reads(run)
        await later(3000)
        closed = ['lost']
        await progresses(run, 'MARK-first')
        expect(marks(run)).to.deep.equal([])
        await ends(run)
      })

      it(`${flow.name}: a later progress state goes no further than the words do: not once a source is closed, nor while no check answers`, async () => {
        const run = await start(flow)
        await reads(run)
        await progresses(run, 'MARK-first')
        answers = 'fails'
        await later(5500)
        await progresses(run, 'MARK-paused')
        expect(marks(run)).to.deep.equal(['MARK-first'])
        answers = 'yes'
        await later(10_000)
        expect(marks(run)).to.deep.equal(['MARK-first', 'MARK-paused'])
        closed = ['lost']
        await later(10_000)
        await progresses(run, 'MARK-closed')
        expect(marks(run)).to.deep.equal(['MARK-first', 'MARK-paused'])
        await ends(run)
      })

      it(`${flow.name}: however many progress states follow a tool's result, they ask once and the words once`, async () => {
        const run = await start(flow)
        await reads(run)
        const counts = [asked.length]
        await later(1100)
        for (let i = 0; i < 12; i += 1) {
          run.ai.send('STATE_SNAPSHOT', { runId: RUN, snapshot: { status: 'running_tool', progress: i } })
          await later(200)
        }
        counts.push(asked.length)
        for (const word of ['MARK-one', 'MARK-two']) {
          run.ai.send('TEXT_MESSAGE_CONTENT', delta(word))
          await settle(20)
        }
        counts.push(asked.length)
        expect(counts).to.deep.equal([1, 2, 3])
        expect(run.res.eventsOf('STATE_SNAPSHOT')).to.have.length(12)
        expect(marks(run)).to.deep.equal(['MARK-one', 'MARK-two'])
        await ends(run)
      })

      for (const how of ['fails', 'never'] as const) {
        it(`${flow.name}: the check ${how === 'fails' ? 'fails' : 'hangs'} for a while: the words wait, and all of them follow in order once it answers`, async () => {
          const run = await start(flow)
          await reads(run)
          await later(3000)
          answers = how
          await speaks(run)
          await later(12_000)
          expect(marks(run)).to.deep.equal([])
          run.ai.send('HEARTBEAT', { runId: RUN })
          await settle(20)
          expect(run.res.eventsOf('HEARTBEAT'), 'the stream still says that it lives').to.not.have.length(0)
          answers = 'yes'
          await later(31_000)
          saidAll(run)
          expect(run.res.events().map((e) => e.event).filter((type) => WORDS.includes(type)).slice(1, 5)).to.deep.equal([
            'REASONING_MESSAGE_CONTENT', 'TOOL_CALL_START', 'TOOL_CALL_ARGS', 'TEXT_MESSAGE_CONTENT',
          ])
          await ends(run)
        })
      }

      it(`${flow.name}: the first check that answers says that a source is closed: what waited is left out`, async () => {
        const run = await start(flow)
        await reads(run)
        await later(3000)
        answers = 'fails'
        await speaks(run)
        await later(6000)
        closed = ['lost']
        answers = 'yes'
        await later(31_000)
        expect(marks(run)).to.deep.equal([])
        await ends(run)
        expect(run.res.body).to.include('Saved.').and.not.include('MARK-')
      })

      it(`${flow.name}: during a pause the asker's other tabs, one opened again too, get no more than this one`, async () => {
        const told: LiveAnswerSnapshot[] = []
        const extension: TurnStreamExtension = {
          respondingAgentView: () => Promise.resolve(undefined),
          runLimits: () => DEFAULT_RUN_LIMITS,
          liveAnswer: () => ({ text: (copy) => told.push(copy), done: () => undefined }),
        }
        sinon.stub(conversationExtensions().turns, 'streamFor').returns(extension)
        const run = await start(flow)
        await reads(run)
        await later(3000)
        answers = 'fails'
        await speaks(run)
        await later(12_000)
        // What a tab opened now is given is the last copy told.
        expect(JSON.stringify(told)).to.not.include('MARK-')
        expect(marks(run)).to.deep.equal([])
        answers = 'yes'
        await later(31_000)
        saidAll(run)
        expect(JSON.stringify(told.at(-1))).to.include('MARK-')
        await ends(run)
      })

      it(`${flow.name}: too much waits: it is left out, even once a check answers, and the end is the saved answer`, async () => {
        const run = await start(flow)
        await reads(run)
        await later(3000)
        answers = 'fails'
        await speaks(run)
        await later(6000)
        for (let n = 0; n < 5; n += 1) run.ai.send('TEXT_MESSAGE_CONTENT', delta(`MARK-long${'x'.repeat(64 * 1024)}`))
        await settle(50)
        answers = 'yes'
        const asks = asked.length
        await later(60_000)
        expect([marks(run), asked.length - asks]).to.deep.equal([[], 0])
        await ends(run)
        expect(run.res.body).to.include('Saved.').and.not.include('MARK-')
      })

      it(`${flow.name}: the run ends during a pause: its end does not wait for the next check`, async () => {
        const run = await start(flow)
        await reads(run)
        await later(3000)
        answers = 'never'
        await speaks(run)
        await later(12_000)
        run.ai.send('RUN_FINISHED', finalAnswer('Saved.'))
        run.ai.finish()
        await settle(50)
        expect(run.res.writableEnded).to.equal(true)
        expect(run.res.body).to.include('Saved.').and.not.include('MARK-')
      })

      it(`${flow.name}: the run ends with no check that answered: what waited is left out, and the end is the saved answer`, async () => {
        const run = await start(flow)
        await reads(run)
        await later(3000)
        answers = 'fails'
        await speaks(run)
        await later(6000)
        await ends(run)
        expect(marks(run)).to.deep.equal([])
        expect(run.res.eventsOf('RUN_FINISHED')).to.have.length(1)
        expect(run.res.body).to.include('Saved.')
      })

      it(`${flow.name}: cited, then 30 s without a frame: its place is empty within one interval, and no word follows`, async () => {
        const run = await start(flow)
        run.ai.send('STATE_DELTA', numbered('Both.', [KEPT, LOST]))
        await settle(20)
        closed = ['lost']
        await later(5000)
        expect(citationsOf(run.res)).to.deep.equal([[KEPT, LOST], [KEPT, placeOf(2)]])
        const asks = asked.length
        await later(25_000)
        expect(asked.length, 'a lost answer is not asked about').to.equal(asks)
        await speaks(run)
        expect(marks(run)).to.deep.equal([])
        await ends(run)
      })

      it(`${flow.name}: every kind of frame after the loss: the page is told to take back what it shows, then come the stream's life and the saved end alone`, async () => {
        const run = await start(flow)
        await reads(run)
        await later(1000)
        await speaks(run)
        saidAll(run)
        const from = run.res.events().length
        closed = ['lost']
        await later(5000)
        const all: Array<[string, Record<string, unknown>]> = [
          ['STEP_STARTED', { stepName: 'sub_agent:MARK-role' }],
          ['RUN_STARTED', { runId: 'child', parentRunId: RUN, threadId: 'MARK-thread' }],
          ['RUN_FINISHED', { runId: 'child', parentRunId: RUN, result: { answer: 'MARK-child' } }],
          ['RUN_ERROR', { runId: 'child', parentRunId: RUN, message: 'MARK-child' }],
          ['STEP_FINISHED', { stepName: 'sub_agent:MARK-role' }],
          ['TEXT_MESSAGE_START', { runId: RUN, messageId: 'MARK-m', role: 'assistant' }],
          ['TEXT_MESSAGE_CONTENT', delta('MARK-word')],
          ['TEXT_MESSAGE_END', { runId: RUN, messageId: 'MARK-m' }],
          ['REASONING_START', { runId: RUN, messageId: 'MARK-r' }],
          ['REASONING_MESSAGE_START', { runId: RUN, messageId: 'MARK-r', role: 'reasoning' }],
          ['REASONING_MESSAGE_CONTENT', { runId: RUN, messageId: 'MARK-r', delta: 'MARK-thought' }],
          ['REASONING_MESSAGE_END', { runId: RUN, messageId: 'MARK-r' }],
          ['REASONING_END', { runId: RUN, messageId: 'MARK-r' }],
          ['TOOL_CALL_START', { runId: RUN, toolCallId: 'c3', toolCallName: 'search', displayName: 'MARK-name' }],
          ['TOOL_CALL_ARGS', { runId: RUN, toolCallId: 'c3', delta: '{"file":"MARK-file.txt"}', argsSummary: 'MARK-input', argsPreview: 'MARK-input' }],
          ['TOOL_CALL_END', { runId: RUN, toolCallId: 'c3' }],
          ['TOOL_CALL_RESULT', { runId: RUN, toolCallId: 'c3', role: 'tool', content: 'MARK-result', resultSummary: 'MARK-result' }],
          ['STATE_SNAPSHOT', { runId: RUN, snapshot: { status: 'running', current_tool: 'MARK-tool', goal_description: 'MARK-goal' } }],
          ['STATE_DELTA', { runId: RUN, delta: [{ op: 'replace', path: '/normalizedAnswer', value: 'MARK-state' }, { op: 'replace', path: '/rawLength', value: 10 }, { op: 'replace', path: '/confidence', value: 'MARK-high' }] }],
          ['STATE_DELTA', { runId: RUN, delta: [{ op: 'replace', path: '/citations', value: [cite('MARK-kept', 1)] }] }],
          ['STATE_DELTA', { runId: RUN, delta: [{ op: 'add', path: '/artifacts/-', value: { fileName: 'MARK-file' } }] }],
          ...['ask_user_question', 'message_discarded', 'tool_unavailable', 'tools_unavailable', 'artifact', 'retrieval_context', 'run_usage', 'conversation_title', 'follow_up_questions'].map(
            (name): [string, Record<string, unknown>] => ['CUSTOM', { runId: RUN, name, value: { messageId: 'MARK-m', text: 'MARK-custom' } }],
          ).filter(([, data]) => data.name !== 'ask_user_question'),
          // Its card is saved with the answer, which the chat judges.
          ['CUSTOM', { runId: RUN, name: 'ask_user_question', value: { questions: [] } }],
          ['status', { status: 'retrying', message: 'MARK-status' }],
          ['HEARTBEAT', {}],
          ['STATE_SNAPSHOT', { runId: RUN, snapshot: { final: true, answer: 'MARK-snapshot', citations: [cite('MARK-kept', 1)], parts: [{ type: 'text', content: 'MARK-part' }] } }],
        ]
        const kinds = new Set(all.map(([type]) => type))
        expect([...RELAYED_EVENT_FIELDS.keys()].filter((type) => !kinds.has(type)), 'every kind the relay knows is here').to.deep.equal([])
        for (const [type, data] of all) run.ai.send(type, data)
        await settle(20)
        await ends(run)
        const after = run.res.events().slice(from).filter((e) => e.event !== 'HEARTBEAT')
        expect(after.map((e) => e.event)).to.deep.equal(['STATE_DELTA', 'RUN_FINISHED'])
        expect((after[0]!.data.delta as unknown[]).at(-1)).to.deep.equal(TAKE_BACK)
        expect(run.res.events().slice(from).some((e) => e.event === 'HEARTBEAT')).to.equal(true)
        expect(JSON.stringify(after)).to.not.include('MARK-')
        expect(JSON.stringify(after)).to.include('Saved.')
      })

      for (const isCited of [true, false]) {
        it(`${flow.name}: ${isCited ? 'cited' : 'read and never cited'}, then no frame: the asker's other tabs have nothing of it within one interval`, async () => {
          const told: LiveAnswerSnapshot[] = []
          sinon.stub(conversationExtensions().turns, 'streamFor').returns({
            respondingAgentView: () => Promise.resolve(undefined),
            runLimits: () => DEFAULT_RUN_LIMITS,
            liveAnswer: () => ({ text: (copy) => told.push(copy), done: () => undefined }),
          })
          const run = await start(flow)
          await reads(run)
          if (isCited) run.ai.send('STATE_DELTA', numbered('MARK-state', [KEPT, LOST]))
          run.ai.send('TEXT_MESSAGE_CONTENT', delta('MARK-word'))
          await settle(20)
          expect(JSON.stringify(told.at(-1))).to.include('MARK-word')
          const before = told.length
          closed = ['lost']
          await later(5000)
          expect(told.length, 'told once').to.equal(before + 1)
          expect(told.at(-1)).to.deep.include({ answer: '', steps: [] })
          expect(told.at(-1)!.citations?.items ?? []).to.deep.equal([])
          await ends(run)
          expect(JSON.stringify(told.slice(before))).to.not.include('MARK')
        })
      }

      it(`${flow.name}: what a service agent read stops nothing, and nothing is asked`, async () => {
        closed = ['kept', 'lost']
        const run = await start(flow)
        await reads(run, { asAgent: true })
        await later(20_000)
        await speaks(run)
        expect(asked.flat()).to.deep.equal([])
        saidAll(run)
        await ends(run)
      })

      it(`${flow.name}: a source closed to someone else stops nothing: it is asked for the asker alone`, async () => {
        closedTo = 'someone else'
        closed = ['kept', 'lost']
        const run = await start(flow)
        await reads(run)
        await later(20_000)
        await speaks(run)
        expect([...askers]).to.deep.equal([String(OWNER)])
        saidAll(run)
        await ends(run)
      })

      it(`${flow.name}: its stream is told what the run was given, and stops asking when it ends`, async () => {
        const given = sinon.spy(CheckedRelay.prototype, 'given')
        const close = sinon.spy(CheckedRelay.prototype, 'close')
        const run = await start(flow)
        expect(given.callCount).to.equal(1)
        expect(close.callCount).to.equal(0)
        await ends(run)
        expect(close.called).to.equal(true)
      })
    }
  })

  describe('one relay by itself', () => {
    const none = { read: undefined, readSoFar: undefined, asAgent: false }
    const frame = (type: string, body: Record<string, unknown>) => `event: ${type}\ndata: ${JSON.stringify({ type, ...body })}\n\n`
    const word = (text: string) => frame('TEXT_MESSAGE_CONTENT', { delta: text })
    const relayOf = () => {
      fakeClock()
      const written: string[] = []
      const check = (ids: readonly string[]): Promise<OwnSources> => {
        asked.push([...ids])
        const denied = ids.filter((id) => closed.includes(id))
        return Promise.resolve({ open: new Set(ids.filter((id) => !denied.includes(id))), denied: new Set(denied) })
      }
      const relay = new CheckedRelay((text) => written.push(text), new LiveSources(check))
      return { relay, written, send: (text: string, said: Partial<Pick<StreamRelay, 'readSoFar'>> = {}) => relay.send(text, { ...none, ...said }) }
    }

    it('what the run was given as history counts, before its first word', async () => {
      closed = ['old']
      const { relay, written, send } = relayOf()
      relay.given({ recordIds: ['old'], complete: true })
      send(word('So'))
      await clock.tickAsync(60_000)
      expect(written).to.deep.equal([frame('STATE_DELTA', { delta: [TAKE_BACK] })])
      relay.close()
    })

    it('a source picked as a filter counts once it is closed', async () => {
      for (const isClosed of [true, false]) {
        closed = isClosed ? ['app'] : []
        const { relay, written, send } = relayOf()
        relay.given({ recordIds: [], picked: ['app'], unopened: ['never'], read: ['seen'], mayLack: ['seen'], complete: true })
        send(word('So'))
        await clock.tickAsync(6000)
        expect(asked.at(-1)).to.deep.equal(['app'])
        expect(written).to.deep.equal(isClosed ? [frame('STATE_DELTA', { delta: [TAKE_BACK] })] : [word('So')])
        relay.close()
        clock.restore()
      }
    })

    it('once lost, the stream still says that it lives and that its run failed, without the failure\'s own words', async () => {
      const { relay, written, send } = relayOf()
      closed = ['a']
      send('', { readSoFar: { recordIds: ['a'], complete: true } })
      send(frame('TOOL_CALL_RESULT', { content: 'Seen before' }), { readSoFar: { recordIds: ['a'], complete: true } })
      await clock.tickAsync(1)
      written.length = 0
      send(frame('HEARTBEAT', {}) + frame('RUN_ERROR', { runId: 'child', parentRunId: 'root', message: 'MARK' }) + word('MARK'))
      send(frame('RUN_ERROR', { runId: 'root', code: 'provider_error', message: 'MARK', details: { a: 'MARK' } }))
      await relay.written()
      const out = written.join('')
      expect(out).to.not.include('MARK').and.not.include('child')
      expect(out.match(/^event: \w+/gm)).to.deep.equal(['event: HEARTBEAT', 'event: RUN_ERROR'])
      expect(out).to.include('"code":"provider_error"')
      relay.close()
    })

    it('an answer that rests on nothing asks nothing and sets no timer; its end leaves none behind; another answer of the chat goes on', async () => {
      const { relay, written, send } = relayOf()
      send(word('So'))
      relay.given(undefined)
      await clock.tickAsync(60_000)
      expect([asked.length, clock.countTimers()]).to.deep.equal([0, 0])
      closed = ['a']
      const other = new CheckedRelay(() => undefined, new LiveSources((ids) => Promise.resolve({ open: new Set(), denied: new Set(ids) })))
      other.given({ recordIds: ['a'], complete: true })
      await clock.tickAsync(1)
      send(word(' on'))
      expect(written).to.deep.equal([word('So'), word(' on')])
      send('', none)
      relay.given({ recordIds: ['b'], complete: true })
      await clock.tickAsync(1)
      expect(clock.countTimers()).to.equal(1)
      relay.close()
      expect(clock.countTimers()).to.equal(0)
    })
  })
})
