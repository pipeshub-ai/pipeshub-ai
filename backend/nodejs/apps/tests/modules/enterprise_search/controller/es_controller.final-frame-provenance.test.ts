import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { settle } from './chat-test-harness'
import { appConfig, Flow, flows, ORG, RUN, startStream } from './streaming-flows'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { ProjectsFeature } from '../../../../src/modules/projects/utils/projects-feature'

/**
 * The Sources tab's Author and Last modified by filters are built from the final frame's citations. Provenance is
 * never stored, so the final frame must add it for the asker as a fetch does: on a new chat's first answer as on a
 * follow-up, for chats and agents alike.
 */

const REC = 'rec-plan'
const PROVENANCE = {
  sourceCreatedAtTimestamp: 1000,
  sourceLastModifiedTimestamp: 2000,
  location: ['Drive', 'Plans'],
  author: { id: 'u-priya', name: 'Priya Rao', isCurrentUser: false },
  lastModifiedBy: { id: 'u-mei', name: 'Mei Tan', isCurrentUser: false },
}

const cited = {
  content: 'The plan ships in May.',
  chunkIndex: 1,
  citationType: 'vectordb|document',
  metadata: { recordId: REC, recordName: 'plan.pdf', orgId: String(ORG), origin: 'CONNECTOR', connector: 'DRIVE', mimeType: 'application/pdf' },
}

type Row = { messageType?: string; citations?: Array<Record<string, any>> }

const sent: Flow[] = flows.filter((f) => !f.regenerate)

describe('the final frame of a streamed turn carries the asker\'s provenance on its citations', () => {
  beforeEach(() => {
    registerAppUpstreams(appConfig)
    sinon.stub(ProjectsFeature, 'isEnabled').resolves(false)
  })
  afterEach(() => {
    registerUpstreams({})
    sinon.restore()
  })

  for (const flow of sent) {
    it(`${flow.name}: the new answer's citations name their author and last editor`, async () => {
      const run = await startStream(
        flow,
        undefined,
        (ai) =>
          ai.replyWith(/\/chat\/records\/access/, (call) => {
            const asked = (call.body.recordIds as string[] | undefined) ?? []
            const include = (call.body.include as string[] | undefined) ?? []
            return {
              status: 200,
              body: {
                accessible: asked,
                accessibleUrls: [],
                unmatchedUrls: [],
                ...(include.includes('provenance') && { provenance: Object.fromEntries(asked.map((id) => [id, PROVENANCE])) }),
              },
            }
          }),
        { wait: false },
      )
      run.ai.send('RUN_FINISHED', { runId: RUN, result: { answer: 'It ships in May [1].', citations: [cited], confidence: 'High' } })
      run.ai.finish()
      await run.done
      await settle()

      const finished = run.res.eventsOf('RUN_FINISHED').at(-1)
      expect(finished, 'a final frame').to.not.equal(undefined)
      const conversation = (finished!.data.result as { conversation: { _id: unknown; title?: unknown; messages: Row[] } }).conversation
      const { messages } = conversation
      // The viewer's view keeps what the frame always carried: the chat, its title, and the saved answer.
      expect(String(conversation._id)).to.equal(String(run.conversation()._id))
      expect(conversation.title).to.equal(run.conversation().title)
      expect(messages.map((m) => String((m as { _id?: unknown })._id))).to.deep.equal([String(run.answer()?._id)])
      const answer = messages.filter((m) => m.messageType === 'bot_response').at(-1)
      const meta = (answer?.citations?.[0]?.citationData ?? answer?.citations?.[0]?.citationId)?.metadata
      expect(meta?.recordId).to.equal(REC)
      expect(meta?.author, 'author').to.deep.equal(PROVENANCE.author)
      expect(meta?.lastModifiedBy, 'last modified by').to.deep.equal(PROVENANCE.lastModifiedBy)
      // What is shown is never what is stored.
      const stored = JSON.stringify(run.store.citations.map((c) => c.toObject()))
      expect(stored).to.not.contain('Priya Rao')
    })
  }
})
