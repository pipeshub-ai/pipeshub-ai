import { expect } from 'chai'
import sinon from 'sinon'
import {
  newReadable,
  redactMessagesFor,
  viewerOf,
  type Readable,
  type ViewerMessage,
} from '../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { setConversationRepository } from '../../../../src/libs/repositories/conversation'

/**
 * A record that was deleted is no longer readable by anyone, but its redaction took its text out of the answer
 * (`sourceRemoved`). Once that redaction finished, the answer is judged on its other sources only, so the reader is
 * told the source was deleted instead of that they lost access. A redaction still pending still hides the answer.
 */

const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const ROOM = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const DANA = 'd00000000000000000000001'
const CAROL = 'c00000000000000000000002'
const appConfig: any = undefined

/** The access service's answers, settled: the deleted record is unreadable, the kept one readable unless `lostKept`. */
const known = (lostKept = false): Readable => {
  const k = newReadable()
  for (const id of ['r-gone', 'r-kept']) k.asked.add(`i:${id}`)
  if (!lostKept) k.ids.add('r-kept')
  return k
}
const cite = (recordId: string, recordDeleted = false) => ({
  citationId: `c-${recordId}`,
  citationData: { _id: `c-${recordId}`, metadata: { recordId, ...(recordDeleted && { recordDeleted: true }) } },
})
const question: ViewerMessage & Record<string, unknown> = {
  _id: 'q1', sessionId: ROOM, seq: 1, messageType: 'user_query', content: 'What does Carol earn?', authorUserId: DANA,
}
const answer = (over: Record<string, unknown>): ViewerMessage & Record<string, unknown> => ({
  _id: 'a2', sessionId: ROOM, seq: 2, messageType: 'bot_response', content: '', requestedBy: DANA, citations: [], ...over,
})
const ownerOf = (m: ViewerMessage): string | undefined =>
  (m as { authorUserId?: string }).authorUserId ?? (m as { requestedBy?: string }).requestedBy
const hiddenOf = (m: object | undefined) => (m as { answerHidden?: unknown } | undefined)?.answerHidden

describe('an answer whose source was deleted and redacted is not hidden as lost access', () => {
  let finished: sinon.SinonStub
  beforeEach(() => {
    finished = sinon.stub().resolves(['r-gone'])
    setConversationRepository({ listRedactedRecordIds: finished } as never)
  })
  afterEach(() => {
    setConversationRepository()
    sinon.restore()
  })

  const view = (a: ViewerMessage, who = DANA, k = known()) =>
    redactMessagesFor(appConfig, viewerOf(who, ORG), [question, a], ownerOf, { known: k })

  it('whole: an answer that used only the deleted record is shown with its source-removed flag', async () => {
    const out = await view(answer({ citations: [cite('r-gone', true)], sourceRemoved: { scope: 'whole' } }))
    expect(hiddenOf(out[1])).to.equal(undefined)
    expect(out[1]).to.deep.include({ sourceRemoved: { scope: 'whole' } })
    expect(finished.calledOnceWith(ORG, ['r-gone'], { finished: true })).to.equal(true)
  })

  it('part: the kept part is shown when the reader can open the source it came from', async () => {
    const out = await view(
      answer({ content: 'Kept [2].', citations: [cite('r-gone', true), cite('r-kept')], sourceRemoved: { scope: 'part' } }),
    )
    expect(hiddenOf(out[1])).to.equal(undefined)
    expect(out[1]).to.deep.include({ content: 'Kept [2].' })
  })

  it("part: the kept part is still hidden when the reader can't open the source it came from", async () => {
    const out = await view(
      answer({ content: 'Kept [2].', citations: [cite('r-gone', true), cite('r-kept')], sourceRemoved: { scope: 'part' } }),
      DANA,
      known(true),
    )
    expect(hiddenOf(out[1])).to.deep.equal({ redacted: true, reason: 'no_longer_accessible' })
  })

  it('a record read, not cited, by another person\'s answer counts once its redaction finished', async () => {
    const out = await view(
      answer({ sourcesRead: { recordIds: ['r-gone'], complete: true }, sourceRemoved: { scope: 'whole' } }),
      CAROL,
    )
    expect(hiddenOf(out[1])).to.equal(undefined)
  })

  it('pending: a redaction not yet finished still hides the answer', async () => {
    finished.resolves([])
    const out = await view(answer({ citations: [cite('r-gone', true)], sourceRemoved: { scope: 'whole' } }))
    expect(hiddenOf(out[1])).to.deep.equal({ redacted: true, reason: 'no_longer_accessible' })
  })

  it('a citation not marked deleted is judged as before, whatever the store says', async () => {
    const out = await view(answer({ citations: [cite('r-gone')] }))
    expect(hiddenOf(out[1])).to.deep.equal({ redacted: true, reason: 'no_longer_accessible' })
    expect(finished.called).to.equal(false)
  })
})
