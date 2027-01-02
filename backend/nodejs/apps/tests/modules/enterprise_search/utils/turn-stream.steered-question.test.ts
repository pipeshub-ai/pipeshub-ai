import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { resetActiveRunsForTests } from '../../../../src/modules/enterprise_search/utils/active-runs'
import { appConfig, delta, finalAnswer, flows, RUN, startStream } from '../controller/streaming-flows'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'

const readMidway = (id: string, text: string) => [
  { runId: RUN, name: 'user_input', value: { messageSeq: 1, content: text } },
  { runId: RUN, name: 'steer_read', value: { ids: [id], items: [{ id, text }] } },
]

const stored = (messages: Array<Record<string, unknown>>) =>
  messages.map((m) => `${String(m.messageType)}:${String(m.content)}`)

// A question the run read midway is one `user_input` step inside the answer's own steps (the run saves it there), so
// the turn stores no row of its own for it: a second row would show it twice.
describe('a question the run read midway (user_input, steer_read)', () => {
  beforeEach(() => registerAppUpstreams(appConfig))
  afterEach(() => registerUpstreams({}))
  beforeEach(() => resetActiveRunsForTests())
  afterEach(() => {
    resetActiveRunsForTests()
    sinon.restore()
  })

  for (const flow of flows.filter((f) => !f.name.startsWith('regenerate'))) {
    it(`${flow.name}: stores no row of its own, and the answer is saved as usual`, async () => {
      const run = await startStream(flow)
      run.ai.send('TEXT_MESSAGE_CONTENT', delta('Looking. '))
      for (const frame of readMidway('m1', 'also check 2025')) run.ai.send('CUSTOM', frame)
      run.ai.send('TEXT_MESSAGE_CONTENT', delta('Done.'))
      run.ai.send('RUN_FINISHED', finalAnswer('Done.'))
      run.ai.finish()
      await run.res.ended

      const rows = stored(run.messages())
      expect(rows.some((r) => r.includes('also check 2025'))).to.equal(false)
      expect(run.answer()?.content).to.equal('Done.')
      expect(rows).to.include('bot_response:Done.')
    })
  }
})
