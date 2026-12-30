import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { CHAT_ERROR_MESSAGES } from '../../../../src/modules/enterprise_search/utils/chat-error-messages'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { ChatSessionMessage } from '../../../../src/modules/enterprise_search/schema/chat.session.message.schema'
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema'
import { settle } from '../controller/chat-test-harness'
import { appConfig, finalAnswer, flows, startStream } from '../controller/streaming-flows'
import { captureLogRecords, inRequestContext, newRequestId, recordsOf } from '../../../helpers/log-capture'

/**
 * A chat deleted while its answer streams takes no new rows, so the answer is not saved and the stream ends with the
 * save-failed frame. That is the designed outcome of the race, not our fault: no line of the request is ERROR.
 */
describe('an answer whose chat was deleted while it streamed', () => {
  beforeEach(() => registerAppUpstreams(appConfig))
  afterEach(() => {
    registerUpstreams({})
    sinon.restore()
  })

  for (const flow of flows.filter((f) => !f.regenerate)) {
    it(`${flow.name}: ends with the save-failed frame and logs the refused writes at WARNING, never ERROR`, async () => {
      const records = captureLogRecords()
      const requestId = newRequestId('deleted-chat')
      const run = await inRequestContext(requestId, () => startStream(flow))
      run.store.sessions.forEach((s) => {
        ;(s as { isDeleted?: boolean }).isDeleted = true
      })

      run.ai.send('RUN_FINISHED', finalAnswer('An answer nobody will read.'))
      run.ai.finish()
      await Promise.race([run.res.ended, settle(40)])

      expect(run.res.writableEnded, 'stream closed').to.equal(true)
      expect(run.res.eventsOf('RUN_ERROR').map((e) => e.data.message)).to.deep.equal([CHAT_ERROR_MESSAGES.saveFailed])
      const mine = recordsOf(records, requestId)
      expect(mine.filter((r) => r.level === 'error').map((r) => r.message)).to.deep.equal([])
      const saving = mine.filter((r) => /^Error saving complete/.test(String(r.message)))
      expect(saving.map((r) => r.level), 'the refused save is still reported').to.deep.equal(['warning'])
    })
  }

  it('a save our own store failed (not a refused write) is still ERROR', async () => {
    const flow = flows.find((f) => f.name === 'streamChat') as (typeof flows)[number]
    const records = captureLogRecords()
    const requestId = newRequestId('save-fault')
    const run = await inRequestContext(requestId, () => startStream(flow))
    ;(ChatSessionMessage.insertMany as unknown as sinon.SinonStub).rejects(new Error('connection to the store closed'))

    run.ai.send('RUN_FINISHED', finalAnswer('Lost answer.'))
    run.ai.finish()
    await Promise.race([run.res.ended, settle(40)])

    const saving = recordsOf(records, requestId).filter((r) => /^Error saving complete/.test(String(r.message)))
    expect(saving.map((r) => r.level)).to.deep.equal(['error'])
  })

  for (const flow of flows.filter((f) => !f.regenerate)) {
    it(`${flow.name}: marking the answer failed when our own store failed is still ERROR, at both sites`, async () => {
      const records = captureLogRecords()
      const requestId = newRequestId('mark-fault')
      const run = await inRequestContext(requestId, () => startStream(flow))
      // A new error per write: the save's and the mark's failures are two failures, each with its own line.
      ;(ChatSessionMessage.insertMany as unknown as sinon.SinonStub).callsFake(() =>
        Promise.reject(new Error('connection to the store closed')),
      )

      run.ai.send('RUN_FINISHED', finalAnswer('Lost answer.'))
      run.ai.finish()
      await Promise.race([run.res.ended, settle(40)])

      expect(run.res.eventsOf('RUN_ERROR').map((e) => e.data.message)).to.deep.equal([CHAT_ERROR_MESSAGES.saveFailed])
      const levelsOf = (pattern: RegExp) =>
        recordsOf(records, requestId)
          .filter((r) => pattern.test(String(r.message)))
          .map((r) => r.level)
      expect(levelsOf(/^(Error marking conversation|Failed to mark agent conversation) as failed$/), 'mark-failed catch').to.deep.equal(['error'])
      expect(levelsOf(/^Failed to mark the unsaved answer as failed$/), 'finishAfterError').to.deep.equal(['error'])
    })
  }

  for (const flow of flows.filter((f) => !f.regenerate)) {
    it(`${flow.name}: a chat deleted while it streamed, then a store failure marking it failed: the second line is ERROR`, async () => {
      const records = captureLogRecords()
      const requestId = newRequestId('deleted-then-fault')
      const run = await inRequestContext(requestId, () => startStream(flow))
      run.store.sessions.forEach((s) => {
        ;(s as { isDeleted?: boolean }).isDeleted = true
      })
      // The save's row allocation finds the chat deleted (404); the mark's allocation then meets our store failing. The
      // two failures have different classes, so the mark's line must take its level from its own failure.
      // `withArgs` counts the allocations already made (the question's row), so the mark's is the save's next one.
      const allocations = (ChatSession.findOneAndUpdate as unknown as sinon.SinonStub).withArgs(
        sinon.match.any,
        sinon.match.has('$inc', sinon.match.has('nextSeq')),
      )
      allocations.onCall(allocations.callCount + 1).callsFake(() => Promise.reject(new Error('connection to the store closed')))

      run.ai.send('RUN_FINISHED', finalAnswer('An answer nobody will read.'))
      run.ai.finish()
      await Promise.race([run.res.ended, settle(40)])

      expect(run.res.eventsOf('RUN_ERROR').map((e) => e.data.message)).to.deep.equal([CHAT_ERROR_MESSAGES.saveFailed])
      const levelsOf = (pattern: RegExp) =>
        recordsOf(records, requestId)
          .filter((r) => pattern.test(String(r.message)))
          .map((r) => r.level)
      expect(levelsOf(/^Error saving complete/), 'the refused save').to.deep.equal(['warning'])
      expect(levelsOf(/^(Error marking conversation|Failed to mark agent conversation) as failed$/), 'mark-failed catch').to.deep.equal(['error'])
      expect(levelsOf(/^Failed to mark the unsaved answer as failed$/), 'finishAfterError').to.deep.equal(['error'])
    })
  }
})
