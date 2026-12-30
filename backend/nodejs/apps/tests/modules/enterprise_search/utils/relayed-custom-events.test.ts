import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { conversationExtensions } from '../../../../src/modules/enterprise_search/services/conversation/conversation-extensions'
import { defaultTurnExtension } from '../../../../src/modules/enterprise_search/services/conversation/turn/default-turn-extension'
import { resetActiveRunsForTests } from '../../../../src/modules/enterprise_search/utils/active-runs'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { settle } from '../controller/chat-test-harness'
import { appConfig, delta, finalAnswer, flows, RUN, startStream } from '../controller/streaming-flows'

const EXTRA = 'extra_event'
const VALUE = { records: { r1: { kind: 'note' } } }

/** One run through the stream bridge that sends `EXTRA` after the answer's text: what the asker's stream got. */
async function runWithExtraEvent(flow: (typeof flows)[number]): Promise<{ names: string[]; values: unknown[]; order: string[] }> {
  const run = await startStream(flow)
  run.ai.send('TEXT_MESSAGE_CONTENT', delta('The answer.'))
  run.ai.send('CUSTOM', { runId: RUN, name: EXTRA, value: VALUE })
  run.ai.send('RUN_FINISHED', finalAnswer('The answer.'))
  run.ai.finish()
  await run.res.ended
  await settle()
  const custom = run.res.eventsOf('CUSTOM').map((e) => e.data as { name?: string; value?: unknown })
  return {
    names: custom.map((d) => d.name ?? ''),
    values: custom.filter((d) => d.name === EXTRA).map((d) => d.value),
    order: run.res.events().map((e) => (e.event === 'CUSTOM' ? `CUSTOM:${(e.data as { name?: string }).name}` : e.event)),
  }
}

/** Names that look like `EXTRA` or like object keys, and a name that is not text: none of them is `EXTRA`. */
const LOOKALIKES = ['EXTRA_EVENT', 'Extra_Event', 'extra_event ', ' extra_event', 'extra-event', 'extraEvent', 'extra_event\u0000',
  'extra_event_more', '__proto__', 'constructor', 'toString', 'hasOwnProperty', 'valueOf', '', 'unknown_x']

/** One run that sends each of `names` (and a numeric name) after the answer's text: the names the asker's stream got. */
async function namesThrough(flow: (typeof flows)[number], names: string[]): Promise<{ got: string[]; stored: string }> {
  const run = await startStream(flow)
  run.ai.send('TEXT_MESSAGE_CONTENT', delta('The answer.'))
  for (const name of names) run.ai.send('CUSTOM', { runId: RUN, name, value: VALUE })
  run.ai.send('CUSTOM', { runId: RUN, name: 42, value: VALUE })
  run.ai.send('RUN_FINISHED', finalAnswer('The answer.'))
  run.ai.finish()
  await run.res.ended
  await settle()
  const sent = new Set([...names, '42'])
  return {
    got: run.res.eventsOf('CUSTOM').map((e) => String((e.data as { name?: unknown }).name)).filter((n) => sent.has(n)),
    stored: JSON.stringify(run.messages()),
  }
}

/**
 * A custom AI-backend event reaches the asker's stream only when the shared list or the turn extension names it. The
 * default extension names none, so a new event stays on the server.
 */
describe('custom events the turn extension lists are forwarded to the asker', () => {
  beforeEach(() => registerAppUpstreams(appConfig))
  afterEach(() => registerUpstreams({}))
  beforeEach(() => resetActiveRunsForTests())
  afterEach(() => {
    resetActiveRunsForTests()
    sinon.restore()
  })

  it('the default extension lists none', () => {
    expect([...defaultTurnExtension.relayedCustomEvents]).to.deep.equal([])
  })

  for (const flow of flows) {
    it(`${flow.name}: an event nobody lists is dropped`, async () => {
      const got = await runWithExtraEvent(flow)
      expect(got.names).to.not.include(EXTRA)
    })

    it(`${flow.name}: an event the extension lists is forwarded whole, after the answer's text and before the end`, async () => {
      sinon.stub(conversationExtensions(), 'turns').value({
        ...conversationExtensions().turns,
        relayedCustomEvents: new Set([EXTRA]),
      })
      const got = await runWithExtraEvent(flow)
      expect(got.values).to.deep.equal([VALUE])
      const at = got.order.indexOf(`CUSTOM:${EXTRA}`)
      expect(at, 'after the text').to.be.greaterThan(got.order.indexOf('TEXT_MESSAGE_CONTENT'))
      expect(at, 'before the final frame').to.be.lessThan(got.order.length - 1)
    })

    it(`${flow.name}: only the exact listed name crosses; case, spacing and key-like lookalikes are dropped`, async () => {
      sinon.stub(conversationExtensions(), 'turns').value({
        ...conversationExtensions().turns,
        relayedCustomEvents: new Set([EXTRA]),
      })
      const { got, stored } = await namesThrough(flow, [...LOOKALIKES, EXTRA])
      expect(got).to.deep.equal([EXTRA])
      expect(stored, 'never stored').to.not.contain('"kind":"note"')
    })

    it(`${flow.name}: the default extension forwards none of them`, async () => {
      const { got } = await namesThrough(flow, [...LOOKALIKES, EXTRA])
      expect(got).to.deep.equal([])
    })
  }
})
