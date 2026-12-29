import { expect } from 'chai'
import sinon from 'sinon'
import {
  givenWithPicks,
  historyForModel,
  newReadable,
  readableRecordIds,
  redactMessagesFor,
  viewerOf,
  type Readable,
  type ViewerMessage,
} from '../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { accessCheckBreakers } from '../../../../src/modules/enterprise_search/utils/access-check-breaker'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { setConversationRepository } from '../../../../src/libs/repositories/conversation'
import { FakeAIBackend } from '../controller/chat-test-harness'
import { answersWithoutLabels } from '../helpers/unlabelled-store'

/**
 * A record published to a person counts for the answers they asked for themselves, while the publication holds: their
 * run read it with their rights. For anyone else's answer only a record the reader can open counts.
 */

const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const ROOM = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const DANA = 'd00000000000000000000001'
const CAROL = 'c00000000000000000000002'
const LOST = { redacted: true, reason: 'no_longer_accessible' }
const UNCONFIRMED = { redacted: true, reason: 'access_check_unavailable' }
const UNNAMED = { redacted: true, reason: 'sources_not_known' }
const NONE = { recordIds: [], complete: true }
const FROM_1 = { recordIds: ['rec-1'], complete: true }

type Row = ViewerMessage & Record<string, unknown>
const settled = (over: Partial<Readable> = {}): Readable => ({
  ...newReadable(),
  asked: new Set(['i:rec-1', 'i:rec-2']),
  ...over,
})
const published = (): Readable => settled({ published: new Set(['rec-1']) })
const cite = (recordId: string) => ({ citationId: `c-${recordId}`, citationData: { _id: `c-${recordId}`, chunkIndex: 1, metadata: { recordId, connector: 'CONFLUENCE' } } })
const ask = (seq: number, over: Record<string, unknown> = {}): Row => ({ _id: `q${seq}`, sessionId: ROOM, seq, messageType: 'user_query', content: 'q', authorUserId: DANA, ...over })
const answer = (seq: number, over: Record<string, unknown> = {}): Row => ({
  _id: `a${seq}`, sessionId: ROOM, seq, messageType: 'bot_response', content: `answer ${seq}`, requestedBy: DANA, citations: [], ...over,
})
const ownerOf = (m: ViewerMessage): string | undefined =>
  (m as { authorUserId?: string }).authorUserId ?? (m as { requestedBy?: string }).requestedBy ?? DANA
const cited = { citations: [cite('rec-1')], sourcesRead: FROM_1, sourcesGiven: NONE }

describe('an answer made from a record published to its asker', () => {
  beforeEach(() => setConversationRepository({ listLabelledAnswers: answersWithoutLabels, listRedactedRecordIds: sinon.stub().resolves([]) } as never))
  afterEach(() => {
    setConversationRepository()
    registerUpstreams({})
    accessCheckBreakers.reset()
    sinon.restore()
  })

  const view = (who: string, known: Readable, ...rows: Row[]) =>
    redactMessagesFor(undefined as never, viewerOf(who, ORG), rows, ownerOf, { known, whole: true })
  const verdict = async (who: string, known: Readable, over: Record<string, unknown>) =>
    ((await view(who, known, ask(1), answer(2, over)))[1] as { answerHidden?: unknown }).answerHidden

  it('its asker reads it, as it is stored: cited, only read, or given by an earlier answer', async () => {
    for (const over of [cited, { sourcesRead: FROM_1, sourcesGiven: NONE }, { sourcesRead: NONE, sourcesGiven: FROM_1 }])
      expect(await verdict(DANA, published(), over), JSON.stringify(over)).to.equal(undefined)
    const stored = answer(2, cited)
    expect((await view(DANA, published(), ask(1), stored))[1]).to.deep.equal(stored)
  })

  it('once it is published to them no more, it is hidden again', async () => {
    expect(await verdict(DANA, settled(), cited)).to.deep.equal(LOST)
  })

  it('another reader it is published to as well does not read it, and is shown nothing of it', async () => {
    const [, seen] = await view(CAROL, published(), ask(1), answer(2, cited))
    expect(seen).to.deep.include({ citations: [], answerHidden: LOST })
    expect(JSON.stringify(seen)).to.not.include('answer 2')
  })

  it('a record outside the publication in the same answer still hides it', async () => {
    const both = { recordIds: ['rec-1', 'rec-2'], complete: true }
    expect(await verdict(DANA, published(), { ...cited, sourcesRead: both, citations: [cite('rec-1'), cite('rec-2')] })).to.deep.equal(LOST)
  })

  it('a copy counts only where it names them as its asker', async () => {
    expect(await verdict(DANA, published(), { ...cited, copied: true })).to.equal(undefined)
    expect(await verdict(DANA, published(), { ...cited, copied: true, requestedBy: undefined })).to.deep.equal(LOST)
  })

  it('while it cannot be read whether it is published: unconfirmed for its asker, closed as before for another reader', async () => {
    const unread = (): Readable => settled({ publishedUnread: new Set(['rec-1']) })
    expect(await verdict(DANA, unread(), cited)).to.deep.equal(UNCONFIRMED)
    expect(await verdict(CAROL, unread(), cited)).to.deep.equal(LOST)
  })

  it('while it cannot be read, that answer and an old one that may repeat it are asked about again; one that names nothing to ask is not', async () => {
    const hiddenIn = (rows: Row[]) => rows.map((m) => (m as { answerHidden?: unknown }).answerHidden)
    const mine = settled({ publishedUnread: new Set(['rec-1']) })
    const rows = await view(DANA, mine, ask(1), answer(2, cited), ask(3), answer(4))
    expect(hiddenIn(rows)).to.deep.equal([undefined, UNCONFIRMED, undefined, UNCONFIRMED])
    expect([...(mine.unconfirmable ?? [])]).to.deep.equal([])
    const askers = settled()
    expect(hiddenIn(await view(DANA, askers, ask(1), answer(2, { sourcesGiven: { recordIds: [], complete: false } })))).to.deep.equal([undefined, UNCONFIRMED])
    expect([...(askers.unconfirmable ?? [])]).to.deep.equal(['a2'])
    // Another reader is told so for good, which nobody asks about again.
    const others = settled()
    expect(hiddenIn(await view(CAROL, others, ask(1), answer(2, { sourcesRead: { recordIds: [], complete: false } })))).to.deep.equal([undefined, UNNAMED])
    expect([...(others.unconfirmable ?? [])]).to.deep.equal([])
  })

  it('their model is told their own answers, and nobody else’s', async () => {
    const theirs = { requestedBy: CAROL }
    const rows = [ask(1), answer(2, cited), ask(3, { authorUserId: CAROL }), answer(4, { ...cited, ...theirs })]
    const told = async (known: Readable) => (await historyForModel(undefined as never, viewerOf(DANA, ORG), rows, known, { agentKey: undefined, ownerId: DANA })).map((m) => m.content)
    expect(await told(published())).to.deep.equal(['q', 'answer 2', 'q', ''])
    expect(await told(settled())).to.deep.equal(['q', '', 'q', ''])
    expect(await told(settled({ publishedUnread: new Set(['rec-1']) }))).to.deep.equal(['q', '', 'q', ''])
  })

  it('an answer that names nobody is the chat owner’s: told to their model, not to another person’s', async () => {
    const rows = [ask(1, { authorUserId: undefined }), answer(2, { ...cited, requestedBy: undefined })]
    const told = async (who: string, known: Readable) => (await historyForModel(undefined as never, viewerOf(who, ORG), rows, known, { agentKey: undefined, ownerId: DANA }))[1]?.content
    expect(await told(DANA, published())).to.equal('answer 2')
    expect(await told(CAROL, published())).to.equal('')
    // A copy that names nobody does not say whose it was, to its owner neither.
    // Copied by this version: its lists say that no memory reached it.
    rows[1] = { ...rows[1]!, copied: true, sourcesRead: { ...FROM_1, memories: false } }
    expect(await told(DANA, published())).to.equal('')
    expect(await told(CAROL, settled({ ids: new Set(['rec-1']) }))).to.equal('answer 2')
  })

  it('the check keeps what is published apart from what the reader can open', async () => {
    const appConfig = { aiBackend: 'http://ai.test', iamBackend: 'http://iam.test', jwtSecret: 's', scopedJwtSecret: 't' } as never
    registerAppUpstreams(appConfig)
    const backend = new FakeAIBackend()
    backend.install()
    backend.replyWith(/\/api\/v1\/chat\/records\/access$/, () => ({
      status: 200,
      body: { accessible: ['rec-2'], published: ['rec-1'], publishedUnread: ['rec-3'] },
    }))
    const known = newReadable()
    await readableRecordIds(appConfig, viewerOf(DANA, ORG), ['rec-1', 'rec-2', 'rec-3'], [], known)
    expect([...known.ids]).to.deep.equal(['rec-2'])
    expect([...known.published!]).to.deep.equal(['rec-1'])
    expect([...known.publishedUnread!]).to.deep.equal(['rec-3'])
    // Picked with a question: only the one that is neither open nor published to its asker gives the answer nothing.
    const given = { recordIds: [], complete: true }
    const filters = { kb: ['rec-1', 'rec-2', 'rec-3', 'rec-4'].map((id) => ({ id, name: id, nodeType: 'kb' })) }
    expect(await givenWithPicks(appConfig, viewerOf(DANA, ORG), filters, given)).to.deep.equal({ ...given, unopened: ['rec-4'] })
  })
})
