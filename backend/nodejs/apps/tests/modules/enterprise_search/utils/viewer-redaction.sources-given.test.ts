import { expect } from 'chai'
import sinon from 'sinon'
import {
  hasUnnamedResults,
  historyForModel,
  namesAllItRead,
  newReadable,
  redactMessagesFor,
  configureHeldSources,
  sourcesGivenBy,
  viewerOf,
  type Readable,
  type ViewerMessage,
} from '../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { MAX_READ_GIVEN, sourcesGivenToOthers, sourcesGivenToRun, type SourcesGiven } from '../../../../src/modules/agent-harness/domain/sources-given'
import { readNothingOf, sourcesReadOfRun } from '../../../../src/modules/agent-harness/domain/sources-read'
import { accessCheckBreakers } from '../../../../src/modules/enterprise_search/utils/access-check-breaker'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'
import { setConversationRepository } from '../../../../src/libs/repositories/conversation'
import { answersWithoutLabels } from '../helpers/unlabelled-store'

/**
 * An answer is judged on every read by its own sources and by those of every earlier answer its run was given. What
 * those runs read without naming it leaves the answer unknown to everyone but its asker. An answer that kept no list
 * of what it read is unknown too; one that kept an empty list read nothing.
 */

const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const ROOM = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const DANA = 'd00000000000000000000001'
const CAROL = 'c00000000000000000000002'
const BEN = 'b00000000000000000000003'
const LOST = { redacted: true, reason: 'no_longer_accessible' }
const UNCONFIRMED = { redacted: true, reason: 'access_check_unavailable' }
/** For someone else's answer that no check can ever decide. */
const UNNAMED = { redacted: true, reason: 'sources_not_known' }
/** The code of an answer that was cut off partway: its text is its content. */
const CUT_OFF = 'answer_cut_off'
const NONE = { recordIds: [], complete: true }
const FROM_1 = { recordIds: ['rec-1'], complete: true }
/** `given` as this build stores it, once every answer before it said that no memory reached it. */
const noMemory = (given: object) => ({ ...given, memories: false })
const appConfig: any = undefined

type Row = ViewerMessage & Record<string, unknown>
const settled = (...opens: string[]): Readable => {
  const known = newReadable()
  for (const id of ['rec-1', 'rec-2', 'kb-1']) known.asked.add(`i:${id}`)
  for (const id of opens) known.ids.add(id)
  // The service agent of these chats opens everything its runs read.
  known.asAgents = new Map([['agent-1', { ...newReadable(), asked: new Set(known.asked), ids: new Set(['rec-1', 'rec-2', 'kb-1']) }]])
  return known
}
const cite = (recordId: string) => ({ citationId: `c-${recordId}`, citationData: { _id: `c-${recordId}`, chunkIndex: 1, metadata: { recordId } } })
const ask = (seq: number): Row => ({ _id: `q${seq}`, sessionId: ROOM, seq, messageType: 'user_query', content: 'q', authorUserId: DANA })
const answer = (seq: number, over: Record<string, unknown> = {}): Row => ({
  _id: `a${seq}`, sessionId: ROOM, seq, messageType: 'bot_response', content: `answer ${seq}`, requestedBy: DANA, citations: [], ...over,
})
const ownerOf = (m: ViewerMessage): string | undefined =>
  (m as { authorUserId?: string }).authorUserId ?? (m as { requestedBy?: string }).requestedBy
const step = (toolName: string) => ({ type: 'tool_call', toolCallId: 't1', toolName, status: 'completed' })

describe('an answer is judged by the sources of the answers it was given', () => {
  beforeEach(() => {
    setConversationRepository({ listRedactedRecordIds: sinon.stub().resolves([]), listMessages: sinon.stub().resolves([]), listLabelledAnswers: answersWithoutLabels } as never)
    // No memory reached a run here; without this the journal another file left in place would be asked.
    configureHeldSources(undefined, async () => false)
  })
  afterEach(() => {
    setConversationRepository()
    configureHeldSources(undefined)
    sinon.restore()
  })

  const view = (who: string, known: Readable, ...rows: Row[]) =>
    redactMessagesFor(appConfig, viewerOf(who, ORG), rows, ownerOf, { known, whole: true })
  const verdict = async (who: string, known: Readable, over: Record<string, unknown>) =>
    ((await view(who, known, ask(1), answer(2, over)))[1] as { answerHidden?: unknown }).answerHidden

  it('its asker: hidden once one of them is lost, whole while all can be opened', async () => {
    const over = { sourcesRead: NONE, sourcesGiven: FROM_1 }
    expect(await verdict(DANA, settled(), over)).to.deep.equal(LOST)
    expect(await verdict(DANA, settled('rec-1'), over)).to.equal(undefined)
  })

  it('another reader: the same, and what those runs read without using it counts as well', async () => {
    expect(await verdict(CAROL, settled(), { sourcesRead: NONE, sourcesGiven: FROM_1 })).to.deep.equal(LOST)
    const over = { sourcesRead: NONE, sourcesGiven: { ...FROM_1, read: ['rec-2'] } }
    expect(await verdict(CAROL, settled('rec-1'), over)).to.deep.equal(LOST)
    expect(await verdict(DANA, settled('rec-1'), over)).to.equal(undefined)
    expect(await verdict(CAROL, settled('rec-1', 'rec-2'), over)).to.equal(undefined)
  })

  it('the answers after one that read a record close and open with it, turn after turn', async () => {
    const rows = [ask(1), answer(2, { sourcesRead: FROM_1, sourcesGiven: NONE })]
    for (const seq of [3, 5]) {
      const sourcesGiven = await sourcesGivenBy(viewerOf(DANA, ORG), rows, rows, { ownerId: DANA })
      rows.push(ask(seq), answer(seq + 1, { sourcesRead: NONE, sourcesGiven }))
    }
    const answers = async (known: Readable) =>
      (await view(CAROL, known, ...rows)).filter((m) => m.messageType === 'bot_response').map((m) => (m as { answerHidden?: unknown }).answerHidden)
    expect(await answers(settled())).to.deep.equal([LOST, LOST, LOST])
    expect(await answers(settled('rec-1'))).to.deep.equal([undefined, undefined, undefined])
  })

  it('a record its run only counted is judged as one it read, and the next answer keeps that it was only counted', async () => {
    const counts = { sourcesRead: { recordIds: ['rec-1', 'rec-2'], complete: true, counted: ['rec-2'] }, sourcesGiven: NONE, citations: [cite('rec-1')] }
    expect(await verdict(CAROL, settled('rec-1'), counts)).to.deep.equal(LOST)
    expect(await verdict(CAROL, settled('rec-1', 'rec-2'), counts)).to.equal(undefined)
    const given = (...rows: Row[]) => sourcesGivenBy(viewerOf(DANA, ORG), rows, rows)
    expect((await given(ask(1), answer(2, counts))).counted).to.deep.equal(['rec-2'])
    // Another answer used it, or a question brought it.
    expect(await given(ask(1), answer(2, counts), ask(3), answer(4, { citations: [cite('rec-2')], sourcesRead: NONE, sourcesGiven: NONE }))).to.not.have.property('counted')
    expect(await given({ ...ask(1), attachments: [{ recordId: 'rec-2' }] }, answer(2, counts))).to.not.have.property('counted')
  })

  describe('what the figures of a record query rest on', () => {
    const QUERY = [step('knowledgegraph__find_records'), { type: 'text', content: 'Seven.' }]
    const tallies = (...recordIds: string[]) => ({
      parts: QUERY, sourcesRead: { recordIds, complete: true, tallied: recordIds, callsCounted: true, memories: false }, sourcesGiven: { ...NONE, memories: false },
    })
    const counts = (...recordIds: string[]) => ({ ...tallies(), sourcesRead: { recordIds, complete: true, counted: recordIds, callsCounted: true, memories: false } })
    const given = (...rows: Row[]) => sourcesGivenBy(viewerOf(DANA, ORG), rows, rows, { ownerId: DANA })
    const chat = async (first: Record<string, unknown>) => {
      const rows = [ask(1), answer(2, first)]
      return [...rows, ask(3), answer(4, { parts: [QUERY[1]], sourcesRead: { ...NONE, callsCounted: true, memories: false }, sourcesGiven: await given(...rows) })]
    }
    const hidden = async (who: string, known: Readable, rows: Row[]) =>
      (await view(who, known, ...rows)).filter((m) => m.messageType !== 'user_query').map((m) => (m as { answerHidden?: unknown }).answerHidden)
    const told = async (known: Readable, rows: Row[]) =>
      (await historyForModel(appConfig, viewerOf(DANA, ORG), rows, known, { agentKey: undefined, ownerId: DANA })).filter((m) => m.messageType === 'bot_response').map((m) => m.content)

    it('counts for another reader, one by one, and for the answers after it', async () => {
      const rows = await chat(tallies('rec-1', 'rec-2'))
      expect(await hidden(CAROL, settled('rec-1', 'rec-2'), rows)).to.deep.equal([undefined, undefined])
      for (const open of [[], ['rec-1'], ['rec-2']]) expect(await hidden(CAROL, settled(...open), rows)).to.deep.equal([LOST, LOST])
    })

    it('does not count for who asked, who keeps the number, in the chat and for their model', async () => {
      const rows = await chat(tallies('rec-1', 'rec-2'))
      expect(await hidden(DANA, settled(), rows)).to.deep.equal([undefined, undefined])
      expect(await told(settled(), [...rows, ask(5)])).to.deep.equal(['answer 2', 'answer 4'])
    })

    it('leaves what an entity search counted as it was: it counts for who asked too', async () => {
      const rows = await chat(counts('rec-1'))
      expect((await hidden(DANA, settled(), rows))[0]).to.deep.equal(LOST)
      expect(await told(settled(), [...rows, ask(5)])).to.deep.equal(['', ''])
    })

    it('one the run read as well counts for who asked', async () => {
      const both = { ...tallies('rec-1', 'rec-2'), sourcesRead: { recordIds: ['rec-1', 'rec-2'], complete: true, tallied: ['rec-2'], callsCounted: true, memories: false } }
      expect(await verdict(DANA, settled('rec-2'), both)).to.deep.equal(LOST)
      expect(await verdict(DANA, settled('rec-1'), both)).to.equal(undefined)
    })

    it("another person's figure given to a later answer counts for whoever asked that one", async () => {
      const rows = [ask(1), answer(2, tallies('rec-1'))]
      const byCarol = await sourcesGivenBy(viewerOf(CAROL, ORG), rows, rows, { ownerId: DANA })
      expect(byCarol).to.deep.include({ recordIds: ['rec-1'], counted: ['rec-1'] })
      expect(byCarol).to.not.have.property('tallied')
    })

    it("a service agent's chat judges it the same way: not for who asked, whatever the agent can open now", async () => {
      const over = { ...tallies('rec-1'), sourcesRead: { recordIds: ['rec-1'], complete: true, tallied: ['rec-1'], callsCounted: true, asAgent: true, memories: false }, respondingAgentKey: 'agent-1' }
      const known = settled()
      known.asAgents = new Map([['agent-1', { ...newReadable(), asked: new Set(known.asked) }]])
      const seen = async (who: string, k: Readable) =>
        ((await redactMessagesFor(appConfig, viewerOf(who, ORG), [ask(1), answer(2, over)], ownerOf, { known: k, whole: true, agentChat: true, agentKey: 'agent-1' }))[1] as { answerHidden?: unknown }).answerHidden
      expect(await seen(DANA, known)).to.equal(undefined)
      expect(await seen(CAROL, known)).to.deep.equal(LOST)
      expect(await seen(CAROL, settled('rec-1'))).to.equal(undefined)
    })
  })

  // In a private chat of Dana's, copied from one she shared with Carol: the rows name nobody but by their note.
  const inCopy = (partAuthorId: unknown, over: Record<string, unknown> = {}) => ({
    copied: true, requestedBy: undefined, metadata: { partAuthorId }, citations: [cite('rec-1')],
    sourcesRead: { recordIds: ['rec-1', 'rec-2'], complete: true, memories: false }, sourcesGiven: { ...NONE, memories: false }, ...over,
  })
  const inHerCopy = async (known: Readable, over: Record<string, unknown>) =>
    ((await redactMessagesFor(appConfig, viewerOf(DANA, ORG), [ask(1), answer(2, over)], () => DANA, { known, whole: true }))[1] as { answerHidden?: unknown }).answerHidden

  it("a copy of another person's answer is judged by all its list names, as in the chat it came from", async () => {
    expect(await inHerCopy(settled('rec-1'), inCopy(CAROL))).to.deep.equal(LOST)
    expect(await inHerCopy(settled('rec-2'), inCopy(CAROL))).to.deep.equal(LOST)
    expect(await inHerCopy(settled('rec-1', 'rec-2'), inCopy(CAROL))).to.equal(undefined)
    // What it was given counts the same way.
    const given = { sourcesRead: { ...FROM_1, memories: false }, sourcesGiven: { ...NONE, read: ['rec-2'], memories: false } }
    expect(await inHerCopy(settled('rec-1'), inCopy(CAROL, given))).to.deep.equal(LOST)
    expect(await inHerCopy(settled('rec-1', 'rec-2'), inCopy(CAROL, given))).to.equal(undefined)
  })

  it("a copy that keeps no list of what its run was given goes by what it read, as the answer it was made from does", async () => {
    expect(await inHerCopy(settled('rec-1', 'rec-2'), inCopy(CAROL, { sourcesGiven: undefined }))).to.equal(undefined)
    expect(await inHerCopy(settled('rec-1'), inCopy(CAROL, { sourcesGiven: undefined }))).to.deep.equal(LOST)
  })

  it("a copy of an answer whose question keeps what its Slack thread said is not known, whatever it lists", async () => {
    const asked = { ...ask(1), content: 'Slack thread context:\nBob: 40.\n\nCurrent slack message/query: which?', copied: true, authorUserId: undefined }
    for (const over of [{}, { sourcesGiven: undefined }]) {
      const rows = await redactMessagesFor(
        appConfig, viewerOf(DANA, ORG), [asked, answer(2, inCopy(CAROL, over))], () => DANA, { known: settled('rec-1', 'rec-2'), whole: true },
      )
      expect((rows[1] as { answerHidden?: unknown }).answerHidden).to.deep.equal(UNNAMED)
    }
  })

  describe('an answer after a copied one that is not shown', () => {
    const shownBy = async (known: Readable, rows: Row[], opts: object = { whole: true }) =>
      (await redactMessagesFor(appConfig, viewerOf(DANA, ORG), rows, () => DANA, { known, ...opts })).map((m) => (m as { answerHidden?: unknown }).answerHidden)
    const hers = { requestedBy: undefined, copied: true, metadata: { partAuthorId: DANA }, citations: [cite('rec-1')], sourcesRead: { ...FROM_1, memories: false } }
    const AFTER: Record<string, Record<string, unknown>> = {
      'her own, given more than could be kept': { ...hers, sourcesGiven: { recordIds: [], readCut: true, tooMany: true, complete: false } },
      'her own, which keeps no list of what it was given and names no source': { ...hers, citations: [], sourcesRead: undefined },
      "another person's, which keeps no list of what it was given": inCopy(CAROL, { sourcesRead: { ...FROM_1, memories: false }, sourcesGiven: undefined }),
      "another person's, which names no source either": inCopy(CAROL, { citations: [], sourcesRead: { ...NONE, memories: false }, sourcesGiven: undefined }),
    }
    for (const [what, over] of Object.entries(AFTER)) {
      const rows = () => [ask(1), answer(2, inCopy(CAROL)), ask(3), answer(4, over)]
      it(`${what}: is not shown either`, async () => {
        expect(await shownBy(settled('rec-1'), rows())).to.deep.equal([undefined, LOST, undefined, UNCONFIRMED])
        expect(await shownBy(settled('rec-1', 'rec-2'), rows())).to.deep.equal([undefined, undefined, undefined, undefined])
      })
      it(`${what}: nor on a page that begins after the copied one`, async () => {
        const rowsBefore = async (_chat: string, before: number) => rows().filter((m) => (m.seq as number) < before).reverse()
        const page = (known: Readable) => shownBy(known, rows().slice(2), { rowsBefore })
        expect(await page(settled('rec-1'))).to.deep.equal([undefined, UNCONFIRMED])
        expect(await page(settled('rec-1', 'rec-2'))).to.deep.equal([undefined, undefined])
      })
    }
    it('a copied failed answer that has text counts as one before it, and a bare error does not', async () => {
      const failed = (parts: object[]) => answer(2, inCopy(CAROL, { messageType: 'error', citations: [], parts }))
      const after = answer(4, inCopy(CAROL, { sourcesRead: { ...FROM_1, memories: false }, sourcesGiven: undefined }))
      const text = [{ type: 'text', content: 'as far as it came', isFinal: true }]
      const rows = (parts: object[]) => [ask(1), failed(parts), ask(3), after]
      expect(await shownBy(settled('rec-1'), rows(text))).to.deep.equal([undefined, LOST, undefined, UNCONFIRMED])
      expect(await shownBy(settled('rec-1', 'rec-2'), rows(text))).to.deep.equal([undefined, undefined, undefined, undefined])
      expect((await shownBy(settled('rec-1'), rows([])))[3]).to.equal(undefined)
      // One cut off partway keeps its text as its content.
      const cutOff = [ask(1), answer(2, inCopy(CAROL, { messageType: 'error', errorCode: CUT_OFF, citations: [], parts: undefined })), ask(3), after]
      expect(await shownBy(settled('rec-1'), cutOff)).to.deep.equal([undefined, LOST, undefined, UNCONFIRMED])
      const rowsBefore = async (_chat: string, before: number) => rows(text).filter((m) => (m.seq as number) < before).reverse()
      expect(await shownBy(settled('rec-1'), rows(text).slice(2), { rowsBefore })).to.deep.equal([undefined, UNCONFIRMED])
    })
    it('one that lists what it was given goes by its lists', async () => {
      const over = { ...hers, sourcesGiven: { ...NONE, memories: false } }
      expect(await shownBy(settled('rec-1'), [ask(1), answer(2, inCopy(CAROL)), ask(3), answer(4, over)])).to.deep.equal([undefined, LOST, undefined, undefined])
    })
  })

  it("someone else who reads the copy's chat is not shown a copy that doesn't say what it was given", async () => {
    const seenBy = async (over: Record<string, unknown>) =>
      ((await redactMessagesFor(appConfig, viewerOf(BEN, ORG), [ask(1), answer(2, inCopy(CAROL, over))], () => DANA, { known: settled('rec-1', 'rec-2'), whole: true }))[1] as { answerHidden?: unknown }).answerHidden
    expect(await seenBy({ sourcesGiven: undefined })).to.deep.equal(UNNAMED)
    expect(await seenBy({})).to.equal(undefined)
  })

  it("a model is given a copied failed answer of another person's only where it says what it was given", async () => {
    const failedCopy = (over: Record<string, unknown>) => answer(2, { ...inCopy(CAROL), messageType: 'error', parts: [{ type: 'text', content: 'as far as it came', isFinal: true }], ...over })
    const told = async (row: Row) =>
      (await historyForModel(appConfig, viewerOf(DANA, ORG), [ask(1), row, ask(3)], settled('rec-1', 'rec-2'), { agentKey: undefined, ownerId: DANA })).map((m) => m.content)
    expect(await told(failedCopy({}))).to.deep.equal(['q', 'answer 2', 'q'])
    expect(await told(failedCopy({ sourcesGiven: undefined }))).to.deep.equal(['q', '', 'q'])
    expect(await told(failedCopy({ sourcesGiven: undefined, messageType: 'bot_response' }))).to.deep.equal(['q', '', 'q'])
    expect(await told(failedCopy({ sourcesGiven: undefined, errorCode: CUT_OFF, parts: [] }))).to.deep.equal(['q', '', 'q'])
    // A bare error holds nothing its run was given.
    expect(await told(failedCopy({ sourcesGiven: undefined, parts: [] }))).to.deep.equal(['q', 'answer 2', 'q'])
  })

  it('a model is given no answer that had the text of a copied failed or stopped one that is left out', async () => {
    const text = [{ type: 'text', content: 'as far as it came', isFinal: true }]
    const later = inCopy(CAROL, { sourcesRead: { ...FROM_1, memories: false }, sourcesGiven: { ...NONE, readCut: true, olderText: true, memories: false } })
    const told = async (known: Readable, before: Record<string, unknown>) =>
      (await historyForModel(appConfig, viewerOf(DANA, ORG), [ask(1), answer(2, inCopy(CAROL, { citations: [], ...before })), ask(3), answer(4, later)], known, { agentKey: undefined, ownerId: DANA })).map((m) => m.content)[3]
    for (const before of [{ messageType: 'error', parts: text }, { messageType: 'error', errorCode: CUT_OFF, parts: undefined }, { status: 'stopped', content: '', parts: text }]) {
      expect(await told(settled('rec-1'), before)).to.equal('')
      expect(await told(settled('rec-1', 'rec-2'), before)).to.equal('answer 4')
    }
    expect(await told(settled('rec-1'), { messageType: 'error', parts: [] })).to.equal('answer 4')
  })

  it("a copy of the reader's own answer, and one whose author is not known, are judged by what they cite", async () => {
    for (const over of [inCopy(DANA), inCopy(null)]) {
      expect(await inHerCopy(settled('rec-1'), over)).to.equal(undefined)
      expect(await inHerCopy(settled('rec-2'), over)).to.deep.equal(LOST)
    }
  })

  it('a record named beside the one it cites counts too: shown only while both can be opened', async () => {
    const over = { citations: [cite('rec-1')], sourcesRead: { recordIds: ['rec-1', 'rec-2'], complete: true }, sourcesGiven: NONE }
    expect(await verdict(CAROL, settled('rec-1'), over)).to.deep.equal(LOST)
    expect(await verdict(CAROL, settled('rec-1', 'rec-2'), over)).to.equal(undefined)
  })

  it('something unnamed among them: hidden from another reader who can open everything named, never from its asker', async () => {
    const over = { sourcesRead: NONE, sourcesGiven: { ...FROM_1, readCut: true } }
    expect(await verdict(CAROL, settled('rec-1'), over)).to.deep.equal(UNNAMED)
    expect(await verdict(DANA, settled('rec-1'), over)).to.equal(undefined)
    const told = async (known: Readable) => (await view(CAROL, known, ask(1), answer(2, over)))[1]!.content
    expect(await told(settled('rec-1'))).to.equal("Not everyone in this chat can see this answer, because its sources aren't known. Ask the question yourself to get an answer from what you can open.")
    expect(await told(settled())).to.contain("it used a source you don't have access to")
  })

  it("one's own card beside such an answer of someone else's stays hidden for the same reason, and does not say that only its asker sees it", async () => {
    const over = { sourcesRead: NONE, sourcesGiven: { ...FROM_1, readCut: true } }
    const card = { ...answer(2, { content: 'search_mail' }), messageType: 'tool_call' }
    const seen = async (who: string) => (await view(who, settled('rec-1'), ask(1), card, answer(3, { ...over, requestedBy: CAROL }))) as unknown as Array<{ content: string; answerHidden?: unknown }>
    const danas = await seen(DANA)
    expect(danas[2]!.answerHidden).to.deep.equal(UNNAMED)
    expect(danas[1]!.answerHidden).to.deep.equal(UNNAMED)
    expect(danas[1]!.content).to.equal("This step is hidden because the sources of an answer in the same turn aren't known.")
  })

  it('more than could be kept: its asker reads it while the earlier answers of the chat show; nobody else does', async () => {
    const over = { citations: [cite('rec-2')], sourcesRead: { recordIds: ['rec-2'], complete: true }, sourcesGiven: { recordIds: [], readCut: true, tooMany: true, complete: false } }
    const rows = [ask(1), answer(2, { citations: [cite('rec-1')], sourcesRead: FROM_1, sourcesGiven: NONE }), ask(3), answer(4, over)]
    const seen = async (who: string, known: Readable) => (await view(who, known, ...rows)).map((m) => (m as { answerHidden?: unknown }).answerHidden)
    expect(await seen(DANA, settled('rec-1', 'rec-2'))).to.deep.equal([undefined, undefined, undefined, undefined])
    expect(await seen(DANA, settled('rec-2'))).to.deep.equal([undefined, LOST, undefined, UNCONFIRMED])
    expect(await seen(CAROL, settled('rec-1', 'rec-2'))).to.deep.equal([undefined, undefined, undefined, UNNAMED])
    const told = async (known: Readable) => (await historyForModel(appConfig, viewerOf(DANA, ORG), rows, known, { agentKey: undefined, ownerId: DANA })).map((m) => m.content)
    expect(await told(settled('rec-2'))).to.deep.equal(['q', '', 'q', ''])
    expect(await told(settled('rec-1', 'rec-2'))).to.deep.equal(['q', 'answer 2', 'q', 'answer 4'])
  })

  it('something it was given could not be named: unconfirmed for its asker too', async () => {
    const over = { sourcesRead: NONE, sourcesGiven: { recordIds: [], readCut: true, complete: false } }
    expect(await verdict(DANA, settled('rec-1'), over)).to.deep.equal(UNCONFIRMED)
    expect(await verdict(CAROL, settled('rec-1'), over)).to.deep.equal(UNNAMED)
  })

  it('no list of what it read is unknown to another reader, an empty one is not; its asker is judged by what it cites', async () => {
    const over = { citations: [cite('rec-1')], sourcesGiven: NONE }
    expect(await verdict(CAROL, settled('rec-1'), over)).to.deep.equal(UNNAMED)
    expect(await verdict(CAROL, settled('rec-1'), { ...over, sourcesRead: NONE })).to.equal(undefined)
    expect(await verdict(DANA, settled('rec-1'), over)).to.equal(undefined)
    expect(await verdict(DANA, settled(), over)).to.deep.equal(LOST)
  })

  it('a copy that kept neither what its run read nor what it was given is unknown to another reader, never to its owner', async () => {
    expect(await verdict(CAROL, settled('rec-1'), { copied: true })).to.deep.equal(UNNAMED)
    expect(await verdict(CAROL, settled('rec-1'), { copied: true, sourcesRead: { ...NONE, memories: false }, sourcesGiven: NONE })).to.equal(undefined)
    expect(await verdict(DANA, settled('rec-1'), { copied: true })).to.equal(undefined)
  })

  it('where the chat’s own knowledge fills the question’s filters, a repeat still goes by what it was given', async () => {
    const asked = { ...ask(1), appliedFilters: { kb: [{ id: 'rec-2', name: 'Plans', nodeType: 'kb', mentioned: false }] } }
    const seen = async (known: Readable) => {
      const rows = [asked, answer(2, { sourcesRead: NONE, sourcesGiven: FROM_1 })]
      const opts = { known, whole: true, agentChat: true }
      return ((await redactMessagesFor(appConfig, viewerOf(DANA, ORG), rows, ownerOf, opts))[1] as { answerHidden?: unknown }).answerHidden
    }
    expect(await seen(settled('rec-2'))).to.deep.equal(LOST)
    // The chat's knowledge alone, not opened to the asker and not used, hides nothing: nor does the next answer keep it.
    expect(await seen(settled('rec-1'))).to.equal(undefined)
    const rows = [asked, answer(2, { citations: [cite('rec-1')], sourcesRead: FROM_1 })]
    expect(await sourcesGivenBy(viewerOf(DANA, ORG), rows, rows, { ownerId: DANA, agentChat: true })).to.deep.equal(noMemory(FROM_1))
  })

  describe('its asker’s own answer that shows no source is judged by what its run read', () => {
    const BOTH = { recordIds: ['rec-1', 'rec-2'], complete: true }

    it('hidden once one of those records is lost, whole again once it opens; so is what was given it', async () => {
      const first = answer(2, { sourcesRead: BOTH, sourcesGiven: NONE })
      const given = await sourcesGivenBy(viewerOf(DANA, ORG), [ask(1), first], [ask(1), first], { ownerId: DANA })
      expect(given).to.deep.equal(noMemory(BOTH))
      const rows = [ask(1), first, ask(3), answer(4, { sourcesRead: NONE, sourcesGiven: given })]
      const seen = async (known: Readable) => (await view(DANA, known, ...rows)).map((m) => (m as { answerHidden?: unknown }).answerHidden)
      expect(await seen(settled('rec-2'))).to.deep.equal([undefined, LOST, undefined, LOST])
      expect(await seen(settled('rec-1', 'rec-2'))).to.deep.equal([undefined, undefined, undefined, undefined])
      expect((await historyForModel(appConfig, viewerOf(DANA, ORG), rows, settled('rec-2'), { agentKey: undefined, ownerId: DANA })).map((m) => m.content)).to.deep.equal(['q', '', 'q', ''])
    })

    it('one that read nothing stays, and so does one whose list is incomplete while what it names is open', async () => {
      expect(await verdict(DANA, settled(), { sourcesRead: NONE, sourcesGiven: NONE })).to.equal(undefined)
      const cut = { ...FROM_1, complete: false }
      expect(await verdict(DANA, settled('rec-1'), { sourcesRead: cut, sourcesGiven: NONE })).to.equal(undefined)
      expect(await verdict(DANA, settled(), { sourcesRead: cut, sourcesGiven: NONE })).to.deep.equal(LOST)
      expect(await verdict(DANA, settled(), { sourcesRead: { recordIds: ['live:1'], complete: true }, sourcesGiven: NONE })).to.equal(undefined)
    })

    it('one that names a source is judged by what it names: a citation or a reference', async () => {
      const read = { sourcesRead: BOTH, sourcesGiven: NONE }
      const open = settled('rec-2')
      expect(await verdict(DANA, open, { ...read, citations: [cite('rec-2')] })).to.equal(undefined)
      expect(await verdict(DANA, open, { ...read, referenceData: [{ name: 'Plan', metadata: { recordId: 'rec-2' } }] })).to.equal(undefined)
      // A reference that names neither a record nor an address says nothing of its source.
      expect(await verdict(DANA, open, { ...read, referenceData: [{ name: 'Plan' }] })).to.deep.equal(LOST)
    })

    const pick = (id: string) => ({ appliedFilters: { kb: [{ id, name: 'Plans', nodeType: 'kb', mentioned: false }] } })

    for (const [content, question] of [
      ['Two files: Plan.docx and Notes.docx.', pick('kb-1')],
      ['Two files: Plan.docx and Notes.docx.', {}],
      ['There are 2 files.', pick('kb-1')],
      ['There are 2 files.', {}],
    ] as const) {
      it(`"${content}", ${'appliedFilters' in question ? 'a collection picked' : 'nothing picked'}: hidden while one file is in the trash, back once it is restored`, async () => {
        const row = answer(2, { content, sourcesRead: BOTH, sourcesGiven: NONE })
        const rows = [{ ...ask(1), ...question }, row]
        const stored = JSON.stringify(rows)
        for (const [viewer, agentChat] of [[DANA, false], [DANA, true], [CAROL, false]] as const) {
          const seen = async (known: Readable) =>
            (await redactMessagesFor(appConfig, viewerOf(viewer, ORG), rows, ownerOf, { known, whole: true, agentChat }))[1] as Row & { answerHidden?: unknown }
          const trashed = await seen(settled('kb-1', 'rec-2'))
          expect(trashed.answerHidden).to.deep.equal(LOST)
          expect(JSON.stringify(trashed)).to.not.include(content)
          expect((await seen(settled('kb-1', 'rec-1', 'rec-2'))).content).to.equal(content)
        }
        const told = async (known: Readable) => (await historyForModel(appConfig, viewerOf(DANA, ORG), rows, known, { agentKey: undefined, ownerId: DANA })).map((m) => m.content)
        expect(await told(settled('kb-1', 'rec-2'))).to.deep.equal(['q', ''])
        expect(await told(settled('kb-1', 'rec-1', 'rec-2'))).to.deep.equal(['q', content])
        // Nothing stored was changed: only the read decides.
        expect(JSON.stringify(rows)).to.equal(stored)
      })
    }

    it('a single record picked, still open and all its run read: stays', async () => {
      const rows = [{ ...ask(1), ...pick('rec-1') }, answer(2, { sourcesRead: FROM_1, sourcesGiven: NONE })]
      expect((await view(DANA, settled('rec-1'), ...rows))[1]).to.not.have.property('answerHidden')
    })

    it('a bare failure stays, one that shows its steps does not', async () => {
      const failed = { messageType: 'error', sourcesRead: FROM_1, sourcesGiven: NONE }
      expect(await verdict(DANA, settled(), failed)).to.equal(undefined)
      expect(await verdict(DANA, settled(), { ...failed, parts: [{ type: 'text', content: 'So far' }] })).to.deep.equal(LOST)
    })

    it('a copy in the reader’s own chat, of their answer or another person’s, is judged the same', async () => {
      for (const requestedBy of [DANA, CAROL]) {
        const rows = [ask(1), answer(2, { copied: true, requestedBy, sourcesRead: FROM_1, sourcesGiven: NONE })]
        const seen = async (known: Readable) =>
          ((await redactMessagesFor(appConfig, viewerOf(DANA, ORG), rows, () => DANA, { known, whole: true }))[1] as { answerHidden?: unknown }).answerHidden
        expect(await seen(settled()), requestedBy).to.deep.equal(LOST)
        expect(await seen(settled('rec-1')), requestedBy).to.equal(undefined)
      }
    })

    it('what a service agent read as itself never counts, but for what the asker brought', async () => {
      const service = {
        complete: true,
        direct: { agents: [{ key: 'agent-1', kind: 'service' }], saVrids: [] },
      }
      const brought = { ...ask(1), attachments: [{ recordId: 'rec-2', recordName: 'notes.pdf' }] }
      for (const over of [{ provenance: service, sourcesRead: BOTH }, { sourcesRead: { ...BOTH, asAgent: true } }]) {
        const read = { ...over, sourcesGiven: NONE }
        const seen = async (known: Readable, ...rows: Row[]) =>
          ((await redactMessagesFor(appConfig, viewerOf(DANA, ORG), rows, ownerOf, { known, whole: true, agentChat: true, agentKey: 'agent-1' })).at(-1) as { answerHidden?: unknown }).answerHidden
        expect(await seen(settled(), ask(1), answer(2, read))).to.equal(undefined)
        expect(await seen(settled('rec-2'), brought, answer(2), ask(3), answer(4, read))).to.equal(undefined)
        expect(await seen(settled(), brought, answer(2), ask(3), answer(4, read))).to.deep.equal(LOST)
      }
    })

    it('in an agent’s chat, an answer from before runs said whom they read as stays', async () => {
      const seen = async (over: Record<string, unknown>) => {
        const opts = { known: settled(), whole: true, agentChat: true }
        const rows = [ask(1), answer(2, { sourcesRead: FROM_1, ...over })]
        return ((await redactMessagesFor(appConfig, viewerOf(DANA, ORG), rows, ownerOf, opts))[1] as { answerHidden?: unknown }).answerHidden
      }
      expect(await seen({})).to.equal(undefined)
      expect(await seen({ provenance: { complete: false, direct: { agents: [] } } })).to.equal(undefined)
      expect(await seen({ provenance: { complete: false, direct: { agents: [{ key: 'a', kind: 'config' }] } } })).to.deep.equal(LOST)
      expect(await seen({ sourcesGiven: NONE })).to.deep.equal(LOST)
    })
  })

  describe('a source the question picked that was closed to its asker as they asked', () => {
    const asked = { ...ask(1), appliedFilters: { kb: [{ id: 'kb-1', name: 'Plans', nodeType: 'kb' }] } }
    const CLOSED = { ...NONE, unopened: ['kb-1'] }
    const seen = async (who: string, known: Readable, over: Record<string, unknown>, ...more: Row[]) =>
      (await view(who, known, asked, answer(2, { sourcesRead: NONE, ...over }), ...more))
        .filter((m) => m.messageType !== 'user_query').map((m) => (m as { answerHidden?: unknown }).answerHidden)

    it('gave their answer nothing, so it shows to them; nobody else reads it while that source is closed to them', async () => {
      expect(await seen(DANA, settled(), { sourcesGiven: CLOSED })).to.deep.equal([undefined])
      expect(await seen(CAROL, settled(), { sourcesGiven: CLOSED })).to.deep.equal([LOST])
      expect(await seen(CAROL, settled('kb-1'), { sourcesGiven: CLOSED })).to.deep.equal([undefined])
    })

    it('one open to them then and lost since, or an answer that does not say, stays hidden', async () => {
      for (const over of [{ sourcesGiven: NONE }, {}]) expect(await seen(DANA, settled(), over)).to.deep.equal([LOST])
    })

    it('what the run read or cited counts all the same', async () => {
      expect(await seen(DANA, settled(), { sourcesGiven: CLOSED, sourcesRead: FROM_1 })).to.deep.equal([LOST])
      expect(await seen(DANA, settled(), { sourcesGiven: CLOSED, citations: [cite('rec-1')] })).to.deep.equal([LOST])
      expect(await seen(DANA, settled(), { sourcesGiven: { ...CLOSED, recordIds: ['kb-1'] } })).to.deep.equal([LOST])
    })

    it('one the run read once it opened counts as read, for this answer and the next', async () => {
      const read = { ...NONE, recordIds: ['kb-1', 'rec-2'] }
      const over = { sourcesGiven: CLOSED, sourcesRead: read, citations: [cite('rec-2')] }
      expect(await seen(DANA, settled('rec-2'), over)).to.deep.equal([LOST])
      expect(await seen(DANA, settled('rec-2', 'kb-1'), over)).to.deep.equal([undefined])
      const rows = [asked, answer(2, over)]
      const given = await sourcesGivenBy(viewerOf(DANA, ORG), rows, rows, { ownerId: DANA })
      expect(given?.unopened ?? []).to.deep.equal([])
      expect(JSON.stringify(given)).to.include('kb-1')
      const next = [ask(3), answer(4, { sourcesRead: NONE, sourcesGiven: given })]
      expect((await seen(DANA, settled('rec-2'), over, ...next))[1]).to.deep.equal(LOST)
    })

    it('the next answer keeps it apart too, and shows', async () => {
      const rows = [asked, answer(2, { sourcesRead: NONE, sourcesGiven: CLOSED })]
      const given = await sourcesGivenBy(viewerOf(DANA, ORG), rows, rows, { ownerId: DANA })
      expect(given).to.deep.equal(noMemory(CLOSED))
      const next = [ask(3), answer(4, { sourcesRead: NONE, sourcesGiven: given })]
      expect(await seen(DANA, settled(), { sourcesGiven: CLOSED }, ...next)).to.deep.equal([undefined, undefined])
      expect(await seen(CAROL, settled(), { sourcesGiven: CLOSED }, ...next)).to.deep.equal([LOST, LOST])
    })
  })

  describe('an answer whose run used something no list names', () => {
    const SEARCH = step('knowledgegraph__search')
    const MCP = step('mcp_tracker_1__get_issue')
    const COUNTED = { callsCounted: true }

    for (const [store, absent] of [
      ['a document', {}],
      ['a table', { label: null, provenance: null, copied: null, status: null, referenceData: null, appliedFilters: null, activityWithheld: null }],
    ] as const) {
      const both = async (over: Record<string, unknown>) => {
        const row = { ...absent, ...over }
        return [await verdict(CAROL, settled('rec-1'), row), await verdict(DANA, settled('rec-1'), row)]
      }

      it(`is its asker's alone, in whatever order it was used, and however its list was stored (${store})`, async () => {
        for (const parts of [[MCP], [SEARCH, MCP], [MCP, SEARCH], [{ ...MCP, status: 'failed' }], [{ ...MCP, status: 'running' }], [step('jira__search')], [step('run_code')], [step('knowledgegraph__find_co_mentioned_entities')]])
          for (const lists of [
            // A list from before calls were counted.
            { sourcesRead: FROM_1, sourcesGiven: NONE },
            { sourcesRead: NONE, sourcesGiven: NONE },
            // None at all, from before lists were kept.
            { sourcesRead: null, sourcesGiven: null },
            {},
            { sourcesRead: { ...FROM_1, ...COUNTED }, sourcesGiven: NONE },
          ])
            expect(await both({ parts, ...lists }), JSON.stringify([parts, lists])).to.deep.equal([UNNAMED, undefined])
        // Its list says so, whatever became of its steps.
        expect(await both({ sourcesRead: { ...FROM_1, ...COUNTED, complete: false }, sourcesGiven: NONE })).to.deep.equal([UNNAMED, undefined])
      })

      it(`one that asked a record query shows only by a whole list stored with its calls counted, also where a call failed (${store})`, async () => {
        const query = step('knowledgegraph__find_records')
        const text = { type: 'text', content: 'Seven.' }
        for (const parts of [[query, text], [SEARCH, query], [{ ...query, status: 'failed' }, query, text], [{ type: 'sub_agent', runId: 'run-2', roleName: 'explorer', parts: [query] }, text]]) {
          const why = JSON.stringify(parts)
          for (const sourcesRead of [FROM_1, NONE, null, undefined, { ...FROM_1, ...COUNTED, complete: false }])
            expect(await both({ parts, sourcesRead, sourcesGiven: NONE }), why).to.deep.equal([UNNAMED, undefined])
          const over = { parts, sourcesRead: { ...FROM_1, tallied: ['rec-1'], ...COUNTED }, sourcesGiven: NONE }
          expect(await both(over), why).to.deep.equal([undefined, undefined])
          expect(await verdict(CAROL, settled(), { ...absent, ...over }), why).to.deep.equal(LOST)
        }
      })

      it(`what brought its run nothing, or only what is named or public, hides it from nobody (${store})`, async () => {
        const quiet = [
          { ...MCP, status: 'blocked' }, { ...MCP, status: 'awaiting_approval' }, { ...MCP, dryRun: { would: 'run' } },
          step('list_toolsets'), step('search_tools'), step('fetch_tools'), step('calculator__evaluate_expression'),
          step('date_calculator__parse_holiday_dates'), step('dynamic__web_search'), step('dynamic__fetch_url'), step('web_search'),
          step('internaltools__ask_user_question'), step('artifacts__save_artifact'), step('image_generator__generate_image'),
          step('remember'), step('recall_memories'), step('write_todos'),
          { type: 'approval', status: 'denied' }, { type: 'plan' }, { type: 'notice' }, { type: 'mcp_sign_in' },
        ]
        for (const one of quiet)
          for (const lists of [{ sourcesRead: FROM_1, sourcesGiven: NONE }, {}])
            expect(await both({ parts: [SEARCH, one, { type: 'text', content: 'So.' }], ...lists }), JSON.stringify([one, lists])).to.deep.equal([undefined, undefined])
      })

      it(`a sub-agent's steps count as its own; one with none stored goes by a list that counted them (${store})`, async () => {
        const sub = (...parts: object[]) => ({ type: 'sub_agent', runId: 'run-2', roleName: 'explorer', parts })
        const lists = { sourcesRead: FROM_1, sourcesGiven: NONE }
        const counted = { ...lists, sourcesRead: { ...FROM_1, ...COUNTED } }
        const asked = step('internal_exploration_agent')
        expect(await both({ ...lists, parts: [asked, sub(SEARCH)] })).to.deep.equal([undefined, undefined])
        expect(await both({ ...lists, parts: [asked, sub(SEARCH, sub(MCP))] })).to.deep.equal([UNNAMED, undefined])
        expect(await both({ ...counted, parts: [asked, sub(MCP)] })).to.deep.equal([UNNAMED, undefined])
        for (const parts of [[sub()], [asked], [{ type: 'engine_task' }]]) {
          expect(await both({ ...lists, parts }), JSON.stringify(parts)).to.deep.equal([UNNAMED, undefined])
          expect(await both({ ...counted, parts }), JSON.stringify(parts)).to.deep.equal([undefined, undefined])
        }
      })
    }

    it('code whose service named all it was given shows to who can open that, and only to them', async () => {
      const over = { parts: [SEARCH, step('run_code')], sourcesRead: { ...FROM_1, ...COUNTED, allNamed: true }, sourcesGiven: NONE }
      expect(await verdict(CAROL, settled('rec-1'), over)).to.equal(undefined)
      expect(await verdict(CAROL, settled(), over)).to.deep.equal(LOST)
    })

    it('a copy that lost its steps goes by a list that counted them, and is hidden without one', async () => {
      const copy = { copied: true, activityWithheld: true, sourcesGiven: NONE }
      expect(await verdict(CAROL, settled('rec-1'), { ...copy, sourcesRead: FROM_1 })).to.deep.equal(UNNAMED)
      expect(await verdict(CAROL, settled('rec-1'), { ...copy, sourcesRead: { ...FROM_1, ...COUNTED, memories: false } })).to.equal(undefined)
    })

    it('a source the reader can’t open says so first, and nothing of the answer is left', async () => {
      const [, seen] = await view(CAROL, settled(), ask(1), answer(2, { content: 'SECRET', parts: [SEARCH, { ...MCP, resultPreview: 'SECRET' }], sourcesRead: FROM_1, sourcesGiven: NONE }))
      expect((seen as { answerHidden?: unknown }).answerHidden).to.deep.equal(LOST)
      const [, other] = await view(CAROL, settled('rec-1'), ask(1), answer(2, { content: 'SECRET', parts: [SEARCH, { ...MCP, resultPreview: 'SECRET' }], sourcesRead: FROM_1, sourcesGiven: NONE }))
      expect(JSON.stringify(other)).to.not.include('SECRET')
    })

    it('another person’s model is told nothing of it, its asker’s is told all', async () => {
      const rows = [ask(1), answer(2, { parts: [SEARCH, MCP], sourcesRead: FROM_1, sourcesGiven: NONE })]
      const told = async (who: string) => (await historyForModel(appConfig, viewerOf(who, ORG), rows, settled('rec-1'), { agentKey: undefined, ownerId: DANA })).map((m) => m.content)
      expect((await told(CAROL))[1]).to.equal('')
      expect((await told(DANA))[1]).to.equal('answer 2')
    })
  })

  describe('a source a question picked that was deleted since', () => {
    const picks = (who: string, mentioned = false): Row => ({
      ...ask(1), authorUserId: who, appliedFilters: { kb: [{ id: 'kb-1', name: 'Plans', nodeType: 'kb', mentioned }] },
    })
    const deleted = (): Readable => {
      const known = settled('rec-1')
      known.deleted = new Set(['kb-1'])
      return known
    }
    const PICKED = { sourcesRead: NONE, sourcesGiven: { ...NONE, picked: ['kb-1'] } }
    const hidden = (rows: ViewerMessage[]) =>
      rows.filter((m) => m.messageType !== 'user_query').map((m) => (m as { answerHidden?: unknown }).answerHidden)

    it('counts for the person who asked as for another reader of an answer given it', async () => {
      expect(await verdict(CAROL, deleted(), PICKED)).to.deep.equal(LOST)
      expect(await verdict(CAROL, deleted(), { sourcesRead: NONE, sourcesGiven: { ...NONE, unopened: ['kb-1'] } })).to.deep.equal(LOST)
      expect(await verdict(DANA, deleted(), PICKED)).to.deep.equal(LOST)
    })

    it('counts in every later answer built on it, for the person who asked as for another reader', async () => {
      const rows = [picks(DANA), answer(2, { sourcesRead: NONE, sourcesGiven: NONE })]
      for (const seq of [3, 5]) {
        const given = await sourcesGivenBy(viewerOf(DANA, ORG), rows, rows, { ownerId: DANA })
        expect(given.picked).to.deep.equal(['kb-1'])
        rows.push(ask(seq), answer(seq + 1, { sourcesRead: NONE, sourcesGiven: given }))
      }
      expect(hidden(await view(CAROL, deleted(), ...rows))).to.deep.equal([LOST, LOST, LOST])
      expect(hidden(await view(DANA, deleted(), ...rows))).to.deep.equal([LOST, LOST, LOST])
    })

    it('counts for the chat’s owner in an answer another person asked for, and in their own unless an agent’s chat only picked it', async () => {
      const rows = (who: string, mentioned: boolean) =>
        [picks(who, mentioned), answer(2, { requestedBy: who, sourcesRead: NONE, sourcesGiven: NONE })]
      const seen = async (who: string, mentioned: boolean, agentChat: boolean) =>
        hidden(await redactMessagesFor(appConfig, viewerOf(DANA, ORG), rows(who, mentioned), () => DANA, { known: deleted(), whole: true, agentChat }))
      for (const [mentioned, agentChat] of [[false, false], [true, false], [true, true], [false, true]] as const) {
        expect(await seen(CAROL, mentioned, agentChat)).to.deep.equal([LOST])
        expect(await seen(DANA, mentioned, agentChat)).to.deep.equal([agentChat && !mentioned ? undefined : LOST])
      }
    })
  })

  it('no list of these sources reaches a reader as a citation', async () => {
    const [, seen] = await view(DANA, settled('rec-1'), ask(1), answer(2, { sourcesRead: NONE, sourcesGiven: FROM_1 }))
    expect(seen!.citations).to.deep.equal([])
  })

  it('what the next answer is told: used, read without use, and whether all of it is named', async () => {
    const given = (over: Record<string, unknown>) => {
      const rows = [ask(1), answer(2, over)]
      return sourcesGivenBy(viewerOf(DANA, ORG), rows, rows, { ownerId: DANA })
    }
    expect(await given({ citations: [cite('rec-1')], sourcesRead: { recordIds: ['rec-1', 'rec-2'], complete: true } })).to.deep.equal(noMemory({
      recordIds: ['rec-1'], read: ['rec-2'], complete: true,
    }))
    expect(await given({ sourcesRead: NONE, sourcesGiven: FROM_1 })).to.deep.equal(noMemory(FROM_1))
    expect(await given({ sourcesRead: NONE, parts: [step('jira__search')] })).to.deep.equal(noMemory({ recordIds: [], readCut: true, complete: true }))
    // Never recorded what it read, and keeps no steps: what it cites is known, the rest is not.
    expect(await given({ citations: [cite('rec-1')] })).to.deep.equal(noMemory({ recordIds: ['rec-1'], readCut: true, complete: true }))
  })

  it('a file made after an answer that shows no source closes with all its run read; not with what the agent may have read as itself', async () => {
    const rows = [ask(1), answer(2, { sourcesRead: { recordIds: ['rec-1', 'rec-2'], complete: true } })]
    const given = (agentChat: boolean) => sourcesGivenBy(viewerOf(DANA, ORG), rows, rows, { ownerId: DANA, agentChat })
    expect(sourcesGivenToRun(await given(false))).to.deep.include({ recordIds: ['rec-1', 'rec-2'] }).and.not.have.property('mayLack')
    // An answer of an agent's chat from before it was kept whom its run read as.
    expect(sourcesGivenToRun(await given(true))).to.deep.include({ recordIds: ['rec-1', 'rec-2'], mayLack: ['rec-1', 'rec-2'] })
  })

  describe('an answer after one whose label names more than its lists', () => {
    const label = (...recordIds: string[]) => ({ complete: true, sources: recordIds.map((recordId) => ({ kind: 'indexed', recordId })) })
    /** What a run that made no call keeps as read, `named` being the label of its answer and `given` what it was given. */
    const listOf = (named: object, given: SourcesGiven) => {
      const events = [{ type: 'x.pipeshub.answer.finalized', runId: 'r', data: { label: named } }] as never
      return (sourcesReadOfRun as (...args: unknown[]) => object | undefined)(events, 'r', [], given) ??
        (readNothingOf as (...args: unknown[]) => object | undefined)(events, 'r', given)
    }
    const LISTS = { sourcesRead: { ...NONE, callsCounted: true, memories: false }, sourcesGiven: { ...NONE, memories: false } }
    const given = (rows: Row[], who = DANA, opts: object = {}) => sourcesGivenBy(viewerOf(who, ORG), rows, rows, { ownerId: DANA, ...opts })
    const next = async (rows: Row[], seq: number, who = DANA, opts: object = {}): Promise<Row[]> => {
      const sourcesGiven = await given(rows, who, opts)
      const before = rows.at(-1)?.label as object
      return [...rows, { ...ask(seq), authorUserId: who }, answer(seq + 1, { runId: `run-${seq}`, requestedBy: who, sourcesGiven, sourcesRead: listOf(before, sourcesGiven), label: before })]
    }

    it('says what it was given: read to its asker, used to another person who asks', async () => {
      for (const over of [LISTS, {}]) {
        const rows = [ask(1), answer(2, { runId: 'run-1', ...over, label: label('rec-1') })]
        expect(await given(rows)).to.deep.include({ recordIds: [], read: ['rec-1'], complete: true })
        expect(await given(rows, CAROL)).to.deep.include({ recordIds: ['rec-1'], complete: true })
        for (const who of [DANA, CAROL]) {
          const last = (await next(rows, 3, who)).at(-1)!
          const over4 = { sourcesRead: last.sourcesRead, sourcesGiven: last.sourcesGiven, requestedBy: who, runId: last.runId }
          expect(await verdict(BEN, settled(), over4), who).to.deep.equal(LOST)
          expect(await verdict(BEN, settled('rec-1'), over4), who).to.equal(undefined)
        }
      }
      // One that names nothing, or that is not whole, says no more than today.
      for (const named of [label(), { complete: false, sources: [] }, undefined])
        expect(await given([ask(1), answer(2, { ...LISTS, label: named })])).to.deep.include({ recordIds: [], complete: true }).and.not.have.property('read')
    })

    it('in an agent’s chat what the agent read stays what its asker may lack, turn after turn', async () => {
      const agent = { agentChat: true, agentKey: 'agent-1' }
      const byAgent = { sourcesRead: { ...FROM_1, asAgent: true, callsCounted: true, memories: false }, sourcesGiven: LISTS.sourcesGiven, label: label('rec-1') }
      const rows = await next(await next([ask(1), answer(2, byAgent)], 3, DANA, agent), 5, DANA, agent)
      const [at4, at6] = [rows[3], rows[5]].map((row) => row?.sourcesGiven as SourcesGiven)
      expect(sourcesGivenToRun(at4!)).to.deep.include({ mayLack: ['rec-1'] })
      expect(at6).to.deep.equal(at4)
      // Named by the label alone, nothing says whom it was read as.
      expect(await given([ask(1), answer(2, { ...LISTS, label: label('rec-1') })], DANA, agent)).to.deep.include({ read: ['rec-1'], mayLack: ['rec-1'] })
      // Read as the asker, it is theirs in every later turn.
      const own = { citations: [cite('rec-1')], sourcesRead: { ...FROM_1, callsCounted: true, memories: false }, sourcesGiven: LISTS.sourcesGiven, label: label('rec-1') }
      const theirs = await next(await next([ask(1), answer(2, own)], 3), 5)
      expect(theirs[5]?.sourcesGiven).to.deep.include({ recordIds: ['rec-1'] }).and.not.have.property('mayLack')
    })

    it('more of them than are kept take nothing from its asker, and nobody else is shown it', async () => {
      for (const count of [MAX_READ_GIVEN - 100, MAX_READ_GIVEN + 200]) {
        const read = Array.from({ length: count }, (_, i) => `big-${String(i).padStart(4, '0')}`)
        const first = { citations: [cite('rec-1')], sourcesRead: { recordIds: ['rec-1', ...read], complete: true, callsCounted: true, memories: false }, sourcesGiven: LISTS.sourcesGiven, label: label('rec-1', ...read) }
        const rows = await next([ask(1), answer(2, first)], 3)
        const known = settled('rec-1')
        for (const id of read) known.asked.add(`i:${id}`)
        const seen = async (who: string) => ((await view(who, known, ...rows)).at(-1) as { answerHidden?: unknown }).answerHidden
        expect(await seen(DANA), `${count}: its asker`).to.equal(undefined)
        expect(await seen(CAROL), `${count}: another reader`).to.not.equal(undefined)
        for (const id of read) known.ids.add(id)
        expect(await seen(CAROL), `${count}: a reader of them all`).to.deep.equal(count > MAX_READ_GIVEN ? UNNAMED : undefined)
      }
    })

    it('a live item leaves the answers after it to their asker', async () => {
      const live = { complete: true, sources: [{ kind: 'live', connector: 'JIRA', externalRecordId: 'KEY-1' }] }
      for (const over of [LISTS, {}]) {
        const last = (await next([ask(1), answer(2, { ...over, label: live })], 3)).at(-1)!
        expect(last.sourcesGiven).to.deep.include({ readCut: true, complete: true })
        const over4 = { sourcesRead: last.sourcesRead, sourcesGiven: last.sourcesGiven }
        expect(await verdict(CAROL, settled('rec-1'), over4)).to.deep.equal(UNNAMED)
        expect(await verdict(DANA, settled('rec-1'), over4)).to.equal(undefined)
      }
    })
  })

  describe('an answer whose stored label names more than its lists', () => {
    const label = (...recordIds: string[]) => ({ complete: true, sources: recordIds.map((recordId) => ({ kind: 'indexed', recordId })) })
    const LISTS = { sourcesRead: { ...NONE, callsCounted: true, memories: false }, sourcesGiven: { ...NONE, memories: false } }
    const store = (rows: Row[], over: object = {}) => {
      const labels = sinon.stub().callsFake((_org: string, _chat: string, last: number) =>
        Promise.resolve(rows.filter((m) => m.messageType !== 'user_query' && (m.seq as number) <= last).map(({ seq, labelVer, label: of, sourcesRead, sourcesGiven }) => ({ seq, labelVer, label: of, sourcesRead, sourcesGiven }))))
      setConversationRepository({ listRedactedRecordIds: sinon.stub().resolves([]), listMessages: sinon.stub().resolves(rows.map((dto) => ({ dto }))), listLabelledAnswers: labels, ...over } as never)
      return labels
    }
    /** As a page reads them: its rows come without their labels. */
    const unlabelled = (rows: Row[]) => rows.map((m) => Object.fromEntries(Object.entries(m).filter(([key]) => key !== 'label')) as Row)
    const page = async (who: string, known: Readable, rows: Row[]) =>
      (await view(who, known, ...unlabelled(rows))).filter((m) => m.messageType === 'bot_response').map((m) => (m as { answerHidden?: unknown }).answerHidden)

    it('follows it, and so does each answer after it, for everyone but their asker', async () => {
      // As the chat loop stores it, or a run that can't say all it was given.
      const after = { ...LISTS, runId: 'run-3' }
      const cut = { ...after, label: { complete: false, sources: [] } }
      for (const over of [LISTS, {}]) {
        const rows = [ask(1), answer(2, { ...over, runId: 'run-1', label: label('rec-1') }), ask(3), answer(4, after), ask(5), answer(6, cut)]
        store(rows)
        expect(await page(CAROL, settled(), rows)).to.deep.equal([LOST, UNCONFIRMED, UNCONFIRMED])
        expect(await page(CAROL, settled('rec-1'), rows)).to.deep.equal([undefined, undefined, undefined])
        expect(await page(DANA, settled(), rows)).to.deep.equal([undefined, undefined, undefined])
        // Read alone, the last one follows it too.
        expect(await page(CAROL, settled(), rows.slice(4))).to.deep.equal([UNCONFIRMED])
        expect(await page(CAROL, settled('rec-1'), rows.slice(4))).to.deep.equal([undefined])
      }
    })

    it('a later answer that says all it was given is judged by that alone', async () => {
      const S = { sourcesRead: { recordIds: ['rec-2'], complete: true, callsCounted: true, memories: false }, sourcesGiven: { ...NONE, memories: false } }
      const listed = { ...S, sourcesRead: { ...S.sourcesRead, recordIds: ['rec-1'] } }
      for (const [first, later] of [
        // The first one's lists name its record: a later one goes by its own, with a label or without.
        [{ ...listed, label: label('rec-1') }, { ...S, label: label('rec-2') }],
        [{ ...listed, label: label('rec-1') }, S],
        // Its label alone does: the later one's own label is whole and leaves it out.
        [{ ...LISTS, label: label('rec-1') }, { ...S, label: label('rec-2') }],
      ]) {
        const rows = [ask(1), answer(2, { ...first, runId: 'run-1' }), ask(3), answer(4, { ...later, runId: 'run-3' })]
        store(rows)
        expect(await page(CAROL, settled('rec-2'), rows)).to.deep.equal([LOST, undefined])
        expect(await page(CAROL, settled(), rows)).to.deep.equal([LOST, LOST])
      }
    })

    it('one whose label names nothing stays as it is', async () => {
      const rows = [ask(1), answer(2, { runId: 'run-1', label: label() })]
      store(rows)
      expect(await page(CAROL, settled(), rows)).to.deep.equal([undefined])
    })

    it('a new label counts at the next read', async () => {
      const rows = [ask(1), answer(2, { ...LISTS, label: label() })]
      store(rows)
      expect(await page(CAROL, settled(), rows)).to.deep.equal([undefined])
      rows[1]!.label = label('rec-1')
      expect(await page(CAROL, settled(), rows)).to.deep.equal([LOST])
      expect(await page(CAROL, settled('rec-1'), rows)).to.deep.equal([undefined])
    })

    it('a record deleted since is one nobody else opens', async () => {
      const rows = [ask(1), answer(2, { ...LISTS, label: label('rec-1') })]
      store(rows, { listRedactedRecordIds: sinon.stub().resolves(['rec-1']) })
      expect(await page(CAROL, settled(), rows)).to.deep.equal([LOST])
      expect(await page(DANA, settled(), rows)).to.deep.equal([undefined])
    })

    it('labels that can not be read leave it unconfirmed, but not for its asker', async () => {
      const rows = [ask(1), answer(2, { ...LISTS, label: label() })]
      store(rows, { listLabelledAnswers: sinon.stub().rejects(new Error('down')) })
      const known = settled('rec-1')
      expect(await page(CAROL, known, rows)).to.deep.equal([UNCONFIRMED])
      expect(known.storeUnread).to.equal(true)
      expect(await page(DANA, settled(), rows)).to.deep.equal([undefined])
    })

    it('an answer written again since its words were read is unconfirmed, and read with its new label the next time', async () => {
      const rows = [ask(1), answer(2, { ...LISTS, labelVer: 'v1', label: label('rec-1') })]
      const labels = store([ask(1), answer(2, { ...LISTS, labelVer: 'v2', label: label() })])
      const known = settled()
      expect(await page(CAROL, known, rows)).to.deep.equal([UNCONFIRMED])
      expect(known.storeUnread).to.equal(true)
      expect(await page(DANA, settled(), rows)).to.deep.equal([undefined])
      expect(await page(CAROL, known, [ask(1), answer(2, { ...LISTS, labelVer: 'v2' })])).to.deep.equal([undefined])
      expect(labels.callCount).to.equal(2)
    })

    it('one from before versions goes by its label, unless it was written again since its words were read', async () => {
      for (const [names, seen] of [[label('rec-1'), LOST], [label(), undefined]] as const) {
        const read = [ask(1), answer(2, LISTS)]
        // One store says there is none, the other nothing.
        for (const none of [{}, { labelVer: null }]) {
          store([ask(1), answer(2, { ...LISTS, ...none, label: names })])
          expect(await page(CAROL, settled(), read)).to.deep.equal([seen])
        }
        // Written again, it has a version: the label is of the new words.
        store([ask(1), answer(2, { ...LISTS, labelVer: 'v1', label: names })])
        expect(await page(CAROL, settled('rec-1'), read)).to.deep.equal([UNCONFIRMED])
        expect(await page(DANA, settled(), read)).to.deep.equal([undefined])
      }
    })

    it('one removed since its words were read is unconfirmed, with a version or without', async () => {
      for (const version of [{}, { labelVer: 'v1' }]) {
        const read = [ask(1), answer(2, { ...LISTS, ...version })]
        store([ask(1)])
        expect(await page(CAROL, settled('rec-1'), read)).to.deep.equal([UNCONFIRMED])
        expect(await page(DANA, settled(), read)).to.deep.equal([undefined])
      }
    })

    it('one whose row does not say its place, and which the store no longer has, is unconfirmed; in the store it goes by its label', async () => {
      const id = 'e'.repeat(24)
      const stored = answer(2, { ...LISTS, _id: id, label: label('rec-1') })
      const frame = [ask(1), answer(2, { ...LISTS, _id: id, seq: undefined, sessionId: undefined })]
      for (const [places, lost, open] of [
        [new Map(), UNCONFIRMED, UNCONFIRMED],
        [new Map([[id, { sessionId: ROOM, seq: 2 }]]), LOST, undefined],
      ] as const) {
        const over = { listMessageLabels: sinon.stub().resolves(places) }
        store([ask(1), stored], over)
        expect(await page(CAROL, settled(), frame)).to.deep.equal([lost])
        const known = settled('rec-1')
        expect(await page(CAROL, known, frame)).to.deep.equal([open])
        expect(known.storeUnread === true).to.equal(places.size === 0)
        expect(await page(DANA, settled(), frame)).to.deep.equal([undefined])
      }
    })

    it('only what an answer in hand counts is asked: not what the ones before a whole label name', async () => {
      const S = { sourcesRead: { recordIds: ['rec-2'], complete: true, callsCounted: true, memories: false }, sourcesGiven: { ...NONE, memories: false } }
      const rows = [ask(1), answer(2, { ...LISTS, label: label('rec-1') }), ask(3), answer(4, { ...S, label: label('rec-2') }), ask(5), answer(6, LISTS)]
      store(rows)
      const idsOf = (call: unknown) => (JSON.parse((call as { body: string }).body) as { recordIds: string[] }).recordIds
      const asked = async (from: number, to: number) => {
        const post = sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: unknown) {
          return { statusCode: 200, data: { accessible: idsOf(this), accessibleUrls: [], unmatchedUrls: [] } } as never
        })
        accessCheckBreakers.reset()
        const seen = await redactMessagesFor({ aiBackend: 'http://ai.test', jwtSecret: 'j', scopedJwtSecret: 's' } as never, viewerOf(CAROL, ORG), unlabelled(rows.slice(from, to)), ownerOf, { known: newReadable(), whole: true })
        expect(seen.some((m) => (m as { answerHidden?: unknown }).answerHidden !== undefined)).to.equal(false)
        const ids = post.thisValues.flatMap(idsOf).sort()
        post.restore()
        return ids
      }
      expect(await asked(2, 4), 'a whole label').to.deep.equal(['rec-2'])
        // `rec-2` is on its own answer's list: its label adds only `rec-1`'s.
      expect(await asked(4, 6), 'no whole label: all before it count').to.deep.equal(['rec-1'])
    })

    it('the labels and the access check share one time', async () => {
      const clock = sinon.useFakeTimers({ now: Date.now(), toFake: ['Date', 'setTimeout', 'clearTimeout'] })
      try {
        const rows = [ask(1), answer(2, { ...LISTS, labelVer: 'v1', label: label('rec-1') })]
        const slow = (value: unknown, ms: number) => new Promise((resolve) => setTimeout(() => resolve(value), ms))
        store(rows, { listLabelledAnswers: () => slow([{ seq: 2, labelVer: 'v1', label: label('rec-1'), ...LISTS }], 4_000) })
        sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(() => slow({ statusCode: 200, data: { accessible: ['rec-1'] } }, 60_000) as never)
        accessCheckBreakers.reset()
        const known = newReadable()
        const began = Date.now()
        let took: number | undefined
        const read = redactMessagesFor({ aiBackend: 'http://ai.test', jwtSecret: 'j', scopedJwtSecret: 's' } as never, viewerOf(CAROL, ORG), unlabelled(rows), ownerOf, { known, whole: true, timeoutMs: 5_000 })
          .then((seen) => { took = Date.now() - began; return seen })
        await clock.tickAsync(30_000)
        expect(((await read)[1] as { answerHidden?: unknown }).answerHidden).to.deep.equal(UNCONFIRMED)
        expect(took).to.be.within(4_900, 5_100)
        expect(known.deadline, 'nothing kept for a later read').to.equal(undefined)
      } finally {
        clock.restore()
      }
    })

    it('are read once for a chat, however long', async () => {
      const rows = Array.from({ length: 500 }, (_, i) => [ask(2 * i + 1), answer(2 * i + 2, { ...LISTS, label: label('rec-1') })]).flat()
      const labels = store(rows)
      const known = settled('rec-1')
      expect(new Set(await page(CAROL, known, rows))).to.deep.equal(new Set([undefined]))
      expect(new Set(await page(CAROL, known, rows.slice(0, 100)))).to.deep.equal(new Set([undefined]))
      expect(labels.callCount).to.equal(1)
    })
  })

  describe('an answer that used code', () => {
    const CODE = { sourcesRead: { ...FROM_1, allNamed: true }, sourcesGiven: NONE, parts: [step('run_code')] }
    const given = (who: string, ...rows: Row[]) => sourcesGivenBy(viewerOf(who, ORG), rows, rows, { ownerId: DANA })

    it('says whether a file made of it names all, turn after turn, for its asker and for another person', async () => {
      const first = await given(DANA, ask(1), answer(2, CODE))
      expect(sourcesGivenToRun(first)).to.deep.equal(FROM_1)
      const next = answer(4, { sourcesRead: { ...NONE, allNamed: true }, sourcesGiven: first, parts: [step('run_code')] })
      for (const who of [DANA, CAROL])
        expect(sourcesGivenToRun(await given(who, ask(1), answer(2, CODE), ask(3), next)), who).to.deep.equal(FROM_1)
    })

    it('from before that was said, with a connector beside it, or on a row that lost its list: not known', async () => {
      const lost = { ...CODE, sourcesGiven: undefined }
      for (const over of [{ ...CODE, sourcesRead: FROM_1 }, { ...CODE, sourcesRead: { ...FROM_1, complete: false, allNamed: true } }, lost])
        expect(sourcesGivenToRun(await given(DANA, ask(1), answer(2, over)))).to.deep.equal({ ...FROM_1, complete: false })
      const jira = answer(4, { sourcesRead: NONE, sourcesGiven: NONE, parts: [step('jira__search')] })
      expect(sourcesGivenToRun(await given(DANA, ask(1), answer(2, CODE), ask(3), jira)).complete).to.equal(false)
    })

    it('shows the answers after it to whoever can open every source, and to nobody else', async () => {
      const first = await given(DANA, ask(1), answer(2, CODE))
      const next = { sourcesRead: NONE, sourcesGiven: first }
      const second = await given(DANA, ask(1), answer(2, CODE), ask(3), answer(4, next))
      for (const over of [next, { ...next, earlierResults: true }, { sourcesRead: NONE, sourcesGiven: second }]) {
        expect(await verdict(CAROL, settled('rec-1'), over)).to.equal(undefined)
        expect(await verdict(CAROL, settled(), over)).to.deep.equal(LOST)
        expect(await verdict(DANA, settled('rec-1'), over)).to.equal(undefined)
      }
      expect(hasUnnamedResults(answer(4, { ...next, earlierResults: true }))).to.equal(false)
    })

    it('its unknown label stays with every answer after it: each is shown while it says that all is named, none after one that can’t', async () => {
      // A run's label joins those of the turns before it, so a plain answer's is unknown here as well.
      const label = { complete: false, sources: [] }
      for (const asAgent of [undefined, true]) {
        const read = { ...FROM_1, memories: false, ...(asAgent && { asAgent }) }
        const rows = [ask(1), answer(2, { ...CODE, label, sourcesRead: { ...read, allNamed: true } })]
        const next = async (sourcesRead: object, over: Record<string, unknown> = {}) => {
          const seq = rows.length + 1
          const sourcesGiven = await sourcesGivenBy(viewerOf(DANA, ORG), rows, rows, { ownerId: DANA, agentChat: asAgent === true })
          rows.push(ask(seq), answer(seq + 1, { label, sourcesRead, sourcesGiven, ...over }))
          return sourcesGiven
        }
        for (const turn of ['first', 'second', 'third']) {
          const given = await next({ ...read, allNamed: true })
          expect(given.allNamed, turn).to.equal(true)
          expect(await verdict(CAROL, settled('rec-1'), { sourcesRead: NONE, sourcesGiven: given }), turn).to.equal(undefined)
          expect(await verdict(CAROL, settled(), { sourcesRead: NONE, sourcesGiven: given }), turn).to.deep.equal(LOST)
        }
        // This one read something no list names, so it says nothing; the word of a later one doesn't make up for it.
        await next(read, { parts: [step('jira__search')] })
        for (const turn of ['right after', 'later']) {
          const given = await next({ ...read, allNamed: true })
          expect(given.allNamed, turn).to.equal(undefined)
          expect(await verdict(CAROL, settled('rec-1', 'rec-2'), { sourcesRead: NONE, sourcesGiven: given }), turn).to.deep.equal(UNNAMED)
        }
      }
    })

    it('what those runs read without using it counts for another reader all the same', async () => {
      const over = { sourcesRead: NONE, sourcesGiven: { ...FROM_1, read: ['rec-2'], readCut: true, allNamed: true } }
      expect(await verdict(CAROL, settled('rec-1'), over)).to.deep.equal(LOST)
      expect(await verdict(CAROL, settled('rec-1', 'rec-2'), over)).to.equal(undefined)
    })

    it('the word holds for the whole answer it is stored with, not over what no check can decide', async () => {
      const live = { recordIds: ['live:1', 'rec-1'], complete: true, allNamed: true }
      for (const [why, over] of Object.entries({
        'a word by the name earlier builds stored it under': { sourcesRead: { ...FROM_1, namesAll: true } },
        'a stopped answer': { status: 'stopped' },
        'a failed one': { messageType: 'error' },
        'a live item': { sourcesRead: live },
        'a reference with an address the vendor alone knows': { referenceData: [{ name: 'PROJ-1', id: '10001', app: 'jira' }] },
        'a list that was cut': { sourcesRead: { ...FROM_1, complete: false, allNamed: true } },
        'no list of what it was given': { sourcesGiven: undefined },
        'one it was given that is not whole': { sourcesGiven: { ...NONE, readCut: true } },
      })) {
        const first = await given(DANA, ask(1), answer(2, { ...CODE, ...over } as Record<string, unknown>))
        expect(first.allNamed, why).to.equal(undefined)
        expect(await verdict(CAROL, settled('rec-1', 'rec-2'), { sourcesRead: NONE, sourcesGiven: first }), why).to.deep.equal(UNNAMED)
      }
      // One word among two answers is none for the other.
      const jira = answer(4, { sourcesRead: NONE, sourcesGiven: NONE, parts: [step('jira__search')] })
      const both = await given(DANA, ask(1), answer(2, CODE), ask(3), jira)
      expect(await verdict(CAROL, settled('rec-1'), { sourcesRead: NONE, sourcesGiven: both })).to.deep.equal(UNNAMED)
    })
  })

  describe('what a model is told of the chat', () => {
    const FOUND = 'What the search returned.'
    const search = { type: 'tool_call', toolCallId: 't1', toolName: 'search', status: 'completed', resultPreview: FOUND }
    // A whole card that names no record: a model is told it as it is.
    const card = {
      type: 'tool_call', toolCallId: 't2', toolName: 'internaltools__ask_user_question', status: 'completed',
      resultPreview: JSON.stringify({ questions: [{ uuid: 'q1', question: 'Which region?', options: [{ id: 'eu', label: 'EU' }] }] }),
    }
    const steps = [search, card, { type: 'text', content: 'It is so.' }]
    const told = (known: Readable, ...rows: Row[]) => historyForModel(appConfig, viewerOf(DANA, ORG), rows, known, { agentKey: undefined, ownerId: DANA })
    const cut = { content: '', parts: [], referenceData: [], citations: [], answerHidden: LOST }

    it('an own answer that names no source: nothing of it once a record its run read is closed, all of it while open', async () => {
      const uncited = answer(2, { sourcesRead: FROM_1, parts: steps, referenceData: [{ name: FOUND }] })
      expect((await told(settled(), ask(1), uncited))[1]).to.deep.include(cut)
      expect((await told(settled('rec-1'), ask(1), uncited))[1]).to.deep.include({ content: 'answer 2', parts: steps })
    })

    it('the answers after it: out when given it or unable to say what they were given, in when given nothing', async () => {
      const rows = [
        ask(1),
        answer(2, { sourcesRead: FROM_1 }),
        answer(3, { sourcesRead: NONE, sourcesGiven: { ...NONE, read: ['rec-1'] } }),
        answer(4, {}),
        answer(5, { sourcesRead: NONE, sourcesGiven: NONE }),
      ]
      const seen = await told(settled(), ...rows)
      expect(seen.map((m) => m.content)).to.deep.equal(['q', '', '', '', 'answer 5'])
      expect((await told(settled('rec-1'), ...rows)).map((m) => m.content)).to.deep.equal(rows.map((m) => m.content))
    })

    it('an answer that cites only open sources: nothing of it where its run read a closed one, its text where its reads are not known', async () => {
      const cited = (over: Record<string, unknown>) =>
        answer(2, { citations: [cite('rec-2')], parts: steps, referenceData: [{ name: FOUND }], ...over })
      expect((await told(settled('rec-2'), ask(1), cited({ sourcesRead: { recordIds: ['rec-1', 'rec-2'], complete: true } })))[1]).to.deep.include(cut)
      for (const over of [
        { sourcesRead: { recordIds: ['rec-2'], complete: false } },
        {},
      ]) {
        const [, seen] = await told(settled('rec-2'), ask(1), cited(over))
        expect(seen!.content, JSON.stringify(over)).to.equal('answer 2')
        expect(JSON.stringify(seen), JSON.stringify(over)).to.not.include(FOUND)
        // The question card they answered is their own words.
        expect(seen!.parts, JSON.stringify(over)).to.deep.equal([{ type: 'tool_call' }, card, steps[2]])
      }
      const [, whole] = await told(settled('rec-2'), ask(1), cited({ sourcesRead: { recordIds: ['rec-2'], complete: true } }))
      expect(whole!.parts).to.deep.equal(steps)
    })

    it('an old answer that cites nothing keeps its text, never its results; the answers around it keep theirs', async () => {
      const kept = answer(4, { sourcesRead: { recordIds: ['rec-2'], complete: true }, sourcesGiven: NONE, parts: steps })
      const seen = await told(settled('rec-2'), ask(1), answer(2, { parts: steps, referenceData: [{ name: FOUND }] }), ask(3), kept)
      expect(seen.map((m) => m.content)).to.deep.equal(['q', 'answer 2', 'q', 'answer 4'])
      expect(JSON.stringify(seen[1])).to.not.include(FOUND)
      expect(seen[3]!.parts).to.deep.equal(steps)
    })

    it('a failure with no steps costs the chat nothing', async () => {
      const kept = answer(2, { sourcesRead: { recordIds: ['rec-2'], complete: true }, sourcesGiven: NONE, parts: steps })
      const seen = await told(settled('rec-2'), ask(1), kept, ask(3), answer(4, { messageType: 'error', runId: 'run-4', sourcesGiven: NONE }))
      expect(seen[1]!.parts).to.deep.equal(steps)
      expect(seen[3]!.content).to.equal('answer 4')
    })

    it('a cited answer given what one left out read goes with it', async () => {
      const rows = [
        ask(1),
        answer(2, { sourcesRead: FROM_1, sourcesGiven: NONE }),
        ask(3),
        answer(4, { citations: [cite('rec-2')], sourcesRead: { recordIds: ['rec-2'], complete: true }, sourcesGiven: { ...NONE, read: ['rec-1'] } }),
      ]
      expect((await told(settled('rec-2'), ...rows)).map((m) => m.content)).to.deep.equal(['q', '', 'q', ''])
    })

    it('what a service agent read as itself is not its asker’s to have lost', async () => {
      const provenance = {
        v: 5,
        direct: { records: [], vrids: [], nodes: [], saVrids: ['rec-1'], personal: [], agents: [{ key: 'agent-1', kind: 'service' }], chat: [], projects: [], marks: [] },
        parents: [],
        complete: true,
        tagset: 2,
        pub: false,
      }
      const [, seen] = await told(settled(), ask(1), answer(2, { provenance, sourcesRead: FROM_1, parts: steps }))
      expect(seen).to.deep.include({ content: 'answer 2', parts: steps })
    })

    it('another person’s answer goes by all its run read, as their screen has it', async () => {
      const carols = (over: Record<string, unknown>) => answer(2, { requestedBy: CAROL, ...over })
      const content = async (known: Readable, over: Record<string, unknown>) => (await told(known, ask(1), carols(over)))[1]!.content
      expect(await content(settled(), { sourcesRead: FROM_1 })).to.equal('')
      expect(await content(settled('rec-1'), { sourcesRead: FROM_1 })).to.equal('answer 2')
      expect(await content(settled('rec-1'), { sourcesGiven: NONE })).to.equal('')
    })

    it('a record removed everywhere is no access lost once its answer was emptied: the answers after it keep theirs', async () => {
      setConversationRepository({ listLabelledAnswers: answersWithoutLabels, listRedactedRecordIds: sinon.stub().resolves(['rec-1']) } as never)
      const after = answer(4, { sourcesRead: NONE, sourcesGiven: NONE, parts: steps })
      const [, emptied, , kept] = await told(
        settled(), ask(1), answer(2, { content: '', parts: [], sourceRemoved: true, sourcesRead: FROM_1, sourcesGiven: NONE }), ask(3), after,
      )
      expect(emptied).to.not.have.property('answerHidden')
      expect(kept).to.deep.include({ content: 'answer 4', parts: steps })
      // One that still has its text holds what the record said.
      const [, still] = await told(settled(), ask(1), answer(2, { sourcesRead: FROM_1, parts: steps }))
      expect(still).to.deep.include({ content: '', parts: [], answerHidden: LOST })
    })
  })

  describe('an old answer on a page, by the answers its chat has before it', () => {
    const FAIR = 'eeeeeeeeeeeeeeeeeeeeeeee'
    const old = (seq: number, sessionId = ROOM) => answer(seq, { sessionId })
    const chat = (sessionId: string, first: Row): Row[] => [{ ...ask(1), sessionId }, { ...first, sessionId }, { ...ask(3), sessionId }]
    const page = async (rowsBefore: sinon.SinonStub, ...rows: Row[]) =>
      (await redactMessagesFor(appConfig, viewerOf(DANA, ORG), rows, ownerOf, { known: settled('rec-2'), rowsBefore })).map(
        (m) => (m as { answerHidden?: unknown }).answerHidden,
      )

    it('hidden once one before it is; the chats read before the time ran out keep their verdict, only the rest wait', async () => {
      const rowsBefore = sinon.stub()
      rowsBefore.withArgs(ROOM).resolves(chat(ROOM, answer(2, { citations: [cite('rec-2')], sourcesRead: NONE, sourcesGiven: NONE })).reverse())
      rowsBefore.withArgs(FAIR).rejects(new Error('out of time'))
      expect(await page(rowsBefore, old(4), { ...old(4, FAIR), _id: 'b4' })).to.deep.equal([undefined, UNCONFIRMED])
      rowsBefore.withArgs(ROOM).resolves(chat(ROOM, answer(2, { citations: [cite('rec-1')], sourcesRead: NONE, sourcesGiven: NONE })).reverse())
      expect(await page(rowsBefore, old(4), { ...old(4, FAIR), _id: 'b4' })).to.deep.equal([UNCONFIRMED, UNCONFIRMED])
    })

    it('the read ends at the first hidden answer before it', async () => {
      const rows = Array.from({ length: 1200 }, (_v, i) => (i % 2 === 0 ? ask(i + 1) : answer(i + 1, { sourcesRead: NONE, sourcesGiven: NONE })))
      rows[1099] = answer(1100, { citations: [cite('rec-1')], sourcesRead: FROM_1, sourcesGiven: NONE })
      const rowsBefore = sinon.stub().callsFake(async (_id: string, before: number, limit: number) =>
        rows.filter((r) => (r.seq as number) < before).reverse().slice(0, limit),
      )
      expect(await page(rowsBefore, old(1201))).to.deep.equal([UNCONFIRMED])
      expect(rowsBefore.callCount).to.equal(1)
      rows[1099] = answer(1100, { sourcesRead: NONE, sourcesGiven: NONE })
      expect(await page(rowsBefore, old(1201))).to.deep.equal([undefined])
    })
  })

  describe('a shared chat whose turns searched, repeated and searched again', () => {
    const text = { type: 'text', content: 'It is so.', runId: 'run-1', isFinal: true }
    const tool = (toolName: string) => ({
      type: 'tool_call', toolCallId: `call-${toolName}`, toolName, args: {}, status: 'completed', runId: 'run-1',
      resultPreview: 'found', resultSummary: 'Found it',
    })
    const DISCOVERED = [tool('search_tools'), tool('fetch_tools'), tool('knowledgegraph__search'), text]
    const COMPLETE = { complete: true, sources: [{ kind: 'indexed', recordId: 'rec-1' }] }
    /** The rows as one store or the other gives them back, each answer given what the ones before it used. */
    const chat = async (steps: object[], over: Record<string, unknown>, absent: Record<string, unknown>): Promise<Row[]> => {
      const rows: Row[] = [{ ...absent, ...ask(1) }, { ...absent, ...answer(2, { sourcesRead: FROM_1, sourcesGiven: NONE, parts: steps, ...over }) }]
      const next = async (seq: number, more: Record<string, unknown>) => {
        const sourcesGiven = await sourcesGivenBy(viewerOf(DANA, ORG), rows, rows, { ownerId: DANA })
        rows.push({ ...absent, ...ask(seq) }, { ...absent, ...answer(seq + 1, { sourcesGiven, ...more }) })
      }
      await next(3, { sourcesRead: NONE, parts: [text] })
      await next(5, { sourcesRead: FROM_1, parts: DISCOVERED })
      return rows
    }
    const hidden = async (who: string, known: Readable, rows: Row[]) =>
      (await view(who, known, ...rows)).filter((m) => m.messageType !== 'user_query').map((m) => (m as { answerHidden?: unknown }).answerHidden)

    for (const [store, absent] of [
      ['a document', {}],
      ['a table', { label: null, provenance: null, copied: null, status: null, referenceData: null, appliedFilters: null, activityWithheld: null }],
    ] as const) {
      it(`every answer shows to a reader who can open what they read, none to one who can't (${store})`, async () => {
        for (const first of ['knowledgegraph__search', 'knowledgegraph__search_entities', 'knowledgegraph__navigate']) {
          const rows = await chat([tool('fetch_tools'), tool(first), text], {}, absent)
          expect(await hidden(CAROL, settled('rec-1'), rows), first).to.deep.equal([undefined, undefined, undefined])
          expect(await hidden(CAROL, settled(), rows), first).to.deep.equal([LOST, LOST, LOST])
        }
      })

      it(`an answer with a step that names nothing, and the later ones, stay hidden from others, never from the asker (${store})`, async () => {
        for (const other of [
          tool('jira__search_issues'), tool('mcp_tracker__list'), tool('coding_sandbox__run'), tool('load_skill'),
          tool('knowledgegraph__find_records'), { type: 'sub_agent', runId: 'run-2', roleName: 'explorer', parts: [] },
        ]) {
          const rows = await chat([tool('knowledgegraph__search'), other, text], {}, absent)
          const why = JSON.stringify(other)
          // The skills are the agent's own and close no answer that read one; what follows can't say what they told.
          const itself = why.includes('load_skill') ? undefined : UNNAMED
          expect(await hidden(CAROL, settled('rec-1'), rows), why).to.deep.equal([itself, UNNAMED, UNNAMED])
          expect(await hidden(DANA, settled('rec-1'), rows), why).to.deep.equal([undefined, undefined, undefined])
        }
      })

      it(`names an entity search could not trace close them too (${store})`, async () => {
        const rows = await chat([tool('knowledgegraph__search_entities'), text], { sourcesRead: { ...FROM_1, complete: false } }, absent)
        expect((await hidden(CAROL, settled('rec-1'), rows)).slice(1)).to.deep.equal([UNNAMED, UNNAMED])
      })
    }

    it('the answers after one with a label go by its label and its steps: both must allow it', async () => {
      const steps = [tool('knowledgegraph__navigate'), text]
      expect((await hidden(CAROL, settled('rec-1'), await chat(steps, { label: COMPLETE }, {}))).slice(1)).to.deep.equal([undefined, undefined])
      expect((await hidden(CAROL, settled('rec-1'), await chat([tool('jira__search_issues'), text], { label: COMPLETE }, {}))).slice(1)).to.deep.equal([UNNAMED, UNNAMED])
      expect((await hidden(CAROL, settled('rec-1'), await chat(steps, { label: { ...COMPLETE, complete: false } }, {}))).slice(1)).to.deep.equal([UNNAMED, UNNAMED])
    })

    it('a copy of the chat is judged the same', async () => {
      // The copy step writes the word of a memory (`withMemoryWord`).
      const copied = (rows: Row[]) =>
        rows.map((m) => (m.messageType === 'user_query' ? m : { ...m, copied: true, sourcesRead: { ...(m.sourcesRead as object), memories: false }, sourcesGiven: sourcesGivenToOthers(m.sourcesGiven) }))
      const plain = copied(await chat(DISCOVERED, {}, {}))
      expect(await hidden(CAROL, settled('rec-1'), plain)).to.deep.equal([undefined, undefined, undefined])
      expect(await hidden(CAROL, settled(), plain)).to.deep.equal([LOST, LOST, LOST])
      const acted = copied(await chat([tool('jira__search_issues'), text], {}, {}))
      expect((await hidden(CAROL, settled('rec-1'), acted)).slice(1)).to.deep.equal([UNNAMED, UNNAMED])
    })
  })

  describe('what else an answer’s run may have been given', () => {
    const given = (...rows: Row[]) => sourcesGivenBy(viewerOf(DANA, ORG), rows, rows, { ownerId: DANA })
    const FIRST = { sourcesRead: FROM_1, sourcesGiven: NONE }

    it('nothing more: the list is whole', async () => {
      // An answer that shows no source may state anything its run read; one that shows some is told apart from the rest.
      expect(await given(ask(1), answer(2, FIRST))).to.deep.equal(noMemory({ recordIds: ['rec-1'], complete: true }))
      const both = { recordIds: ['rec-1', 'rec-2'], complete: true }
      expect(await given(ask(1), answer(2, { ...FIRST, sourcesRead: both, citations: [cite('rec-1')] }))).to.deep.equal(noMemory({
        recordIds: ['rec-1'], read: ['rec-2'], complete: true,
      }))
    })

    it('an answer whose run was given its chat’s turns is stored with an unknown label: its own lists name all of it, or it is not known', async () => {
      const next = async (over: Record<string, unknown>) => {
        const row = answer(2, {
          label: { complete: false, sources: [] },
          sourcesRead: { ...FROM_1, callsCounted: true },
          sourcesGiven: NONE,
          ...over,
        })
        return (await sourcesGivenBy(viewerOf(DANA, ORG), [ask(1), row], [ask(1), row], { ownerId: DANA })).readCut
      }
      expect(await next({})).to.equal(undefined)
      for (const over of [
        { sourcesRead: FROM_1 },
        { sourcesRead: undefined },
        { sourcesRead: { ...FROM_1, callsCounted: true, complete: false } },
        { sourcesRead: { recordIds: ['live:1'], complete: true, callsCounted: true } },
        { sourcesGiven: undefined },
        { sourcesGiven: { ...NONE, readCut: true } },
        { parts: [step('mcp_tracker__list')], sourcesRead: FROM_1 },
        { status: 'stopped' },
        { messageType: 'error' },
      ])
        expect(await next(over), JSON.stringify(over)).to.equal(true)
    })

    it('results an earlier answer was given with no whole list, or a reference no record is known for, are not named', async () => {
      const noList = answer(2, { sourcesRead: NONE, earlierResults: true })
      const cutList = answer(2, { sourcesRead: NONE, earlierResults: true, sourcesGiven: { ...NONE, readCut: true } })
      const reference = answer(2, { ...FIRST, referenceData: [{ name: 'Alpha plan', id: 'a1' }] })
      for (const row of [noList, cutList, reference]) expect((await given(ask(1), row)).readCut).to.equal(true)
      const named = answer(2, { ...FIRST, earlierResults: true, referenceData: [{ name: 'Alpha plan', id: 'a1', recordId: 'rec-1' }] })
      expect(await given(ask(1), named)).to.not.have.property('readCut')
    })

    it('the file of a question whose answer it is not given counts for others', async () => {
      const withFile = { ...ask(1), attachments: [{ recordId: 'rec-2' }] } as Row
      expect(await given(withFile)).to.deep.equal(noMemory({ recordIds: [], read: ['rec-2'], complete: true }))
    })

    it('the file of a message added to the run is its question’s too: a reader who can’t open it does not see what repeats the reply about it', async () => {
      const added = (over: Record<string, unknown> = {}) => answer(2, {
        sourcesRead: { ...NONE, callsCounted: true }, sourcesGiven: NONE,
        parts: [
          { type: 'text', content: 'A story.' },
          { type: 'user_input', content: 'And what is in this file?', messageSeq: 1, attachments: [{ recordId: 'rec-2' }], ...over },
          { type: 'text', content: 'The file says 4711.' },
          { type: 'user_input', content: 'Now say quince', messageSeq: 2 },
          { type: 'text', content: 'quince', isFinal: true },
        ],
      })
      const sourcesGiven = await given(ask(1), added())
      expect(sourcesGiven.recordIds).to.deep.equal(['rec-2'])
      const next = { sourcesRead: NONE, sourcesGiven }
      expect(await verdict(CAROL, settled(), next)).to.deep.equal(LOST)
      expect(await verdict(CAROL, settled('rec-2'), next)).to.equal(undefined)
      // The run never took it, so no reply is about it.
      expect((await given(ask(1), added({ consumed: false }))).recordIds).to.deep.equal([])
    })

    it('a run that failed after it replied: what it read counts for the next answer, which may repeat the reply', async () => {
      const failed = (over: Record<string, unknown> = {}) => answer(2, {
        messageType: 'error', content: 'This run took too long.', runId: 'run-1', sourcesRead: FROM_1, sourcesGiven: NONE,
        parts: [
          { type: 'text', content: 'The plan says 4711.', keptAnswer: true },
          { type: 'user_input', content: 'And the other one?', messageSeq: 1 },
          { type: 'text', content: 'This run took too long.', isFinal: true },
        ],
        ...over,
      })
      const next = async (row: Row) => ({ sourcesRead: NONE, sourcesGiven: await given(ask(1), row) })
      expect(await verdict(CAROL, settled(), await next(failed()))).to.deep.equal(LOST)
      expect(await verdict(CAROL, settled('rec-1'), await next(failed({ sourcesRead: undefined })))).to.deep.equal(UNNAMED)
    })

    it('a run whose list of reads is incomplete, failed or ended at its deadline: nobody else is shown the next answer, which may repeat a reply its page dropped', async () => {
      const cut = { ...FROM_1, complete: false }
      const ended = { messageType: 'bot_response', content: 'What I have so far.', parts: [{ type: 'text', content: 'What I have so far.', isFinal: true }] }
      for (const over of [{ messageType: 'error', content: 'This run took too long.' }, ended]) {
        const sourcesGiven = await given(ask(1), answer(2, { runId: 'run-1', sourcesRead: cut, sourcesGiven: NONE, ...over }))
        expect(await verdict(CAROL, settled('rec-1'), { sourcesRead: NONE, sourcesGiven }), over.messageType).to.deep.equal(UNNAMED)
      }
    })
  })

  describe('a follow-up in a chat from before runs kept what they read', () => {
    const TEXT = { type: 'text', content: 'It is so.' }
    const SEARCH = { ...step('knowledgegraph__search'), args: '{"query":"plans"}', resultPreview: 'found' }
    const OLD = { citations: [cite('rec-1')], parts: [SEARCH, TEXT] }
    const PLAIN = { sourcesRead: NONE, parts: [TEXT] }
    /** As a failure, and an answer stopped while the model was still thinking, were stored. */
    const FAILED = { messageType: 'error', content: 'Please try again', citations: [], parts: [] }
    const STOPPED_EARLY = { status: 'stopped', content: '', citations: [], parts: [{ type: 'reasoning', content: 'Hm' }, { type: 'text', content: '' }] }
    const KEPT = { recordIds: ['rec-1'], readCut: true, olderText: true, complete: true }
    const opts = { ownerId: DANA }
    const given = (rows: Row[], told: Row[] = rows, who = DANA) => sourcesGivenBy(viewerOf(who, ORG), rows, told, opts)
    /** `rows`, then `count` plain follow-ups, each given everything before it. */
    const followed = async (rows: Row[], count = 1, over: Record<string, unknown> = {}): Promise<Row[]> => {
      const all = [...rows]
      for (let i = 0; i < count; i += 1) {
        const seq = all.length + 1
        const sourcesGiven = await given(all)
        all.push(ask(seq), answer(seq + 1, { ...PLAIN, sourcesGiven, ...over }))
      }
      return all
    }
    const hidden = async (who: string, known: Readable, rows: Row[]) =>
      (await view(who, known, ...rows)).filter((m) => m.messageType !== 'user_query').map((m) => (m as { answerHidden?: unknown }).answerHidden)
    /** The follow-up alone, to a reader who can open every source. */
    const alone = (sourcesGiven: unknown, over: Record<string, unknown> = {}) =>
      verdict(CAROL, settled('rec-1', 'rec-2', 'kb-1'), { ...PLAIN, sourcesGiven, ...over })

    for (const [store, absent] of [
      ['a document', {}],
      ['a table', {
        label: null, provenance: null, copied: null, status: null, referenceData: null, appliedFilters: null, activityWithheld: null,
        sourcesRead: null, sourcesGiven: null, earlierResults: null, attachments: null,
      }],
    ] as const) {
      const old = (seq: number, over: Record<string, unknown> = {}): Row[] =>
        [{ ...absent, ...ask(seq) }, { ...absent, ...answer(seq + 1, { ...OLD, ...over }) }] as unknown as Row[]

      it(`shows to a reader who can open its sources, turn after turn, and to nobody else (${store})`, async () => {
        const one = await followed(old(1), 2)
        expect(one[3]!.sourcesGiven).to.deep.equal(noMemory(KEPT))
        expect(await hidden(CAROL, settled('rec-1'), one)).to.deep.equal([undefined, undefined, undefined])
        expect(await hidden(CAROL, settled(), one)).to.deep.equal([LOST, LOST, LOST])
        expect(await hidden(DANA, settled('rec-1'), one)).to.deep.equal([undefined, undefined, undefined])

        const two = await followed([...old(1), ...old(3, { citations: [cite('rec-2')] })])
        expect(await hidden(CAROL, settled('rec-1', 'rec-2'), two)).to.deep.equal([undefined, undefined, undefined])
        expect(await alone(two[5]!.sourcesGiven)).to.equal(undefined)
        expect(await verdict(CAROL, settled('rec-2'), { ...PLAIN, sourcesGiven: two[5]!.sourcesGiven })).to.deep.equal(LOST)
      })

      it(`the same after one that only read public pages (${store})`, async () => {
        const page = { citationId: 'c-web', citationData: { _id: 'c-web', chunkIndex: 1, metadata: { recordId: 'https://a.test/x', webUrl: 'https://a.test/x', origin: 'WEB_SEARCH' } } }
        const rows = await followed(old(1, { citations: [page], parts: [step('web_search'), TEXT] }))
        const known = settled()
        known.asked.add('u:https://a.test/x')
        known.unmatched.add('https://a.test/x')
        expect(await hidden(CAROL, known, rows)).to.deep.equal([undefined, undefined])
      })

      it(`a failure or a stopped answer in the chat does not close what follows (${store})`, async () => {
        for (const [why, over] of Object.entries({
          'a failure': FAILED,
          'stopped while it was thinking': STOPPED_EARLY,
          'stopped, with a source it cites': { status: 'stopped' },
          'stopped, and read public pages only': { status: 'stopped', citations: [], parts: [step('web_search'), TEXT] },
        })) {
          for (const chat of [[...old(1), ...old(3, over)], [...old(1, over), ...old(3)]]) {
            const rows = await followed(chat, 2)
            expect(rows[5]!.sourcesGiven, why).to.deep.equal(noMemory(KEPT))
            expect(await hidden(CAROL, settled('rec-1'), rows), why).to.deep.equal([undefined, undefined, undefined, undefined])
            // The source closed since: every answer that used it, and what was built on it, is hidden.
            const closed = await hidden(CAROL, settled(), rows)
            expect([closed[2], closed[3]], why).to.deep.equal([LOST, LOST])
          }
        }
      })

      it(`a failure hidden by its question's file does not close a follow-up that was not given the file's answer (${store})`, async () => {
        const rows = [...old(1), ...old(3, FAILED)]
        rows[2] = { ...rows[2]!, appliedFilters: { kb: [{ id: 'kb-1', name: 'Plans', nodeType: 'kb', mentioned: true }] } } as Row
        const sourcesGiven = { ...KEPT }
        const all = [...rows, ask(5), answer(6, { ...PLAIN, sourcesGiven })]
        expect(await hidden(CAROL, settled('rec-1'), all)).to.deep.equal([undefined, LOST, undefined])
        // An answer hidden the same way does.
        const answered = [...rows.slice(0, 3), { ...rows[3]!, messageType: 'bot_response' } as Row, ...all.slice(4)]
        expect(await hidden(CAROL, settled('rec-1'), answered)).to.deep.equal([undefined, LOST, UNCONFIRMED])
        // The follow-up alone, and a page that starts after the first answer: the chat before it is read from the store.
        const seen = async (chat: Row[], from: number) => {
          const rowsBefore = async (_id: string, before: number, limit: number) => chat.filter((m) => (m.seq as number) < before).reverse().slice(0, limit)
          const shown = await redactMessagesFor(appConfig, viewerOf(CAROL, ORG), chat.slice(from), ownerOf, { known: settled('rec-1'), rowsBefore, sessionId: ROOM })
          return (shown.at(-1) as { answerHidden?: unknown }).answerHidden
        }
        for (const from of [0, 2, 5]) {
          expect(await seen(all, from), `from ${from}`).to.equal(undefined)
          expect(await seen(answered, from), `from ${from}`).to.deep.equal(UNCONFIRMED)
        }
        // A failure withheld from the asker's own model leaves nothing missing.
        const failed = [...rows.slice(2), ...old(5)]
        const told = await given(failed, [failed[0]!, { ...failed[1]!, content: '', answerHidden: LOST } as Row, ...failed.slice(2)])
        expect(told).to.deep.equal(noMemory(KEPT))
      })

      it(`stays with its asker where the older answer does not name all it brought (${store})`, async () => {
        const nested = { type: 'sub_agent', runId: 'r', roleName: 'explorer', parts: [] }
        for (const [why, over] of Object.entries({
          code: { parts: [step('run_code'), TEXT] },
          'a connector': { parts: [SEARCH, step('jira__search_issues'), TEXT] },
          'a connector call that failed': { parts: [{ ...step('jira__search_issues'), status: 'failed' }, TEXT] },
          'an MCP server': { parts: [step('mcp_tracker__list'), TEXT] },
          SQL: { parts: [step('sql__execute_sql_query'), TEXT] },
          'a report on records it does not list': { parts: [step('knowledgegraph__find_records'), TEXT] },
          'a sub-agent without its steps': { parts: [nested, TEXT] },
          'no steps kept': { parts: [] },
          'stopped after a search it cites nothing of': { status: 'stopped', citations: [] },
          'stopped, saved without its text': { status: 'stopped', parts: [SEARCH] },
          'stopped before it wrote, after a search': { status: 'stopped', content: '', citations: [], parts: [SEARCH, { type: 'text', content: '' }] },
          'stopped before it wrote, with a run of its own': { ...STOPPED_EARLY, runId: 'run-1' },
          'failed after a search': { ...FAILED, parts: [SEARCH] },
          'failed, with a run of its own': { ...FAILED, runId: 'run-1' },
          copied: { copied: true },
          'steps left out': { activityWithheld: true },
          'results it was given': { earlierResults: true },
          'a run it names, with no list': { runId: 'run-1' },
          'a label and no list': { label: { complete: false, sources: [] } },
          'a list that is whole': { sourcesRead: FROM_1, parts: [step('knowledgegraph__navigate'), TEXT] },
          'a live citation': { citations: [cite('rec-1'), cite('live:1')] },
          'a sub-agent whose steps used a connector': { parts: [{ ...nested, parts: [step('jira__search_issues')] }, TEXT] },
          'an empty citation': { citations: [cite('rec-1'), null] },
          'a citation that names nothing': { citations: [{ citationId: 'c-0', citationData: { _id: 'c-0', chunkIndex: 1, metadata: {} } }] },
          'a reference only the vendor knows': { referenceData: [{ name: 'PROJ-1', id: '10001', app: 'jira' }] },
        })) {
          const kept = await given(old(1, over))
          expect(kept, why).to.not.have.property('olderText')
          expect(await alone(kept), why).to.deep.equal(UNNAMED)
        }
      })
    }

    const old = (seq: number, over: Record<string, unknown> = {}): Row[] => [ask(seq), answer(seq + 1, { ...OLD, ...over })]

    describe('a failed or a stopped answer that kept its lists', () => {
      const COUNTED = { ...NONE, callsCounted: true }
      const failed = { ...FAILED, runId: 'run-1', sourcesRead: COUNTED }
      const stopped = { runId: 'run-1', status: 'stopped', citations: [], parts: [SEARCH, TEXT], sourcesRead: { ...FROM_1, callsCounted: true } }
      const READS_1 = { sourcesRead: FROM_1, parts: [SEARCH, TEXT] }
      const cut = (seq: number, over: Record<string, unknown>): Row[] => [ask(seq), answer(seq + 1, over)]

      it('is judged by them, as a finished one is, in an older chat and in a new one', async () => {
        for (const [why, over] of Object.entries({
          'a failure': failed,
          'a failure in a table': { ...failed, sourcesGiven: null, label: null, status: null, copied: null },
          'stopped while it was thinking': { ...STOPPED_EARLY, runId: 'run-1', sourcesRead: COUNTED },
          'stopped after a search it cites nothing of': stopped,
        })) {
          for (const first of [old(1), cut(1, READS_1)]) {
            const lists = { sourcesGiven: await given(first) }
            for (const chat of [[...first, ...cut(3, { ...over, ...lists })], [...cut(1, over), ...first.map((m) => ({ ...m, seq: (m.seq as number) + 2, _id: `later-${String(m.seq)}` }) as Row)]]) {
              const rows = await followed(chat, 2)
              expect(await hidden(CAROL, settled('rec-1'), rows), why).to.deep.equal([undefined, undefined, undefined, undefined])
              expect((await hidden(CAROL, settled(), rows)).slice(-2), why).to.deep.equal([LOST, LOST])
            }
          }
        }
      })

      it('closes what follows to a reader who can’t open a source it names', async () => {
        for (const over of [failed, stopped]) {
          const rows = await followed([...old(1), ...cut(3, { ...over, sourcesRead: { recordIds: ['rec-2'], complete: true, callsCounted: true }, sourcesGiven: await given(old(1)) })], 2)
          expect((await hidden(CAROL, settled('rec-1', 'rec-2'), rows)).slice(-2)).to.deep.equal([undefined, undefined])
          expect((await hidden(CAROL, settled('rec-1'), rows)).slice(-2)).to.deep.equal([LOST, LOST])
        }
      })

      it('closes what follows where they don’t say all', async () => {
        for (const [why, over] of Object.entries({
          'no list of what it read': { sourcesRead: undefined },
          'a list that is cut': { sourcesRead: { ...FROM_1, complete: false, callsCounted: true } },
          'a list that did not count its calls': { sourcesRead: FROM_1 },
          'a live item': { sourcesRead: { recordIds: ['live:1'], complete: true, callsCounted: true } },
          'a cut list of what it was given': { sourcesGiven: { ...FROM_1, complete: false } },
          'it was given what nothing names': { sourcesGiven: { ...FROM_1, readCut: true } },
          'a connector': { parts: [step('jira__search_issues'), TEXT] },
          'steps left out': { activityWithheld: true },
          'a copy': { copied: true },
          'results it was given': { earlierResults: true, sourcesGiven: undefined },
        })) {
          for (const base of [failed, stopped]) {
            const rows = await followed([...cut(1, READS_1), ...cut(3, { ...base, sourcesGiven: FROM_1, ...over })])
            expect((await hidden(CAROL, settled('rec-1'), rows)).at(-1), why).to.not.equal(undefined)
          }
        }
      })
    })

    it('a citation whose row is gone leaves it unknown', async () => {
      setConversationRepository({ listLabelledAnswers: answersWithoutLabels, listRedactedRecordIds: sinon.stub().resolves([]), getCitations: sinon.stub().resolves([]), sourcesReadOf: async () => new Map() } as never)
      const kept = await given(old(1, { citations: [{ citationId: 'gone' }] }))
      expect(kept).to.include({ complete: false }).and.not.have.property('olderText')
      expect(await alone(kept)).to.deep.equal(UNNAMED)
    })

    it('says nothing when an answer or a file before the older one was not given', async () => {
      const rows = [...old(1), ...old(3, { citations: [cite('rec-2')] })]
      const closed = async (told: Row[], stored = rows) => {
        const kept = await given(stored, told)
        expect(kept).to.not.have.property('olderText')
        expect(await alone(kept)).to.deep.equal(UNNAMED)
      }
      await closed(rows.slice(2))
      await closed([rows[0]!, { ...rows[1]!, content: '', answerHidden: LOST } as Row, ...rows.slice(2)])
      const emptied = [rows[0]!, { ...rows[1]!, content: '', sourceRemoved: true } as Row, ...rows.slice(2)]
      await closed(emptied, emptied)
      const file = { ...ask(1), attachments: [{ recordId: 'rec-1' }] } as Row
      await closed(rows.slice(2), [file, ...rows.slice(2)])
      // An answer after it changes nothing of what it was given.
      expect(await given(rows, rows.slice(0, 2))).to.deep.equal(noMemory(KEPT))
    })

    it('one older answer that names all does not speak for another that does not', async () => {
      const kept = await given([...old(1), ...old(3, { parts: [step('jira__search_issues'), TEXT] })])
      expect(kept).to.not.have.property('olderText')
      expect(await alone(kept)).to.deep.equal(UNNAMED)
    })

    it('a follow-up given results again, or one that read what it can’t name, stays with its asker', async () => {
      const kept = await given(old(1))
      expect(await alone(kept, { earlierResults: true })).to.deep.equal(UNNAMED)
      const next = await given(await followed(old(1), 1, { parts: [step('jira__search_issues'), TEXT] }))
      expect(await alone(next)).to.deep.equal(UNNAMED)
      const again = await given(await followed(old(1), 1, { earlierResults: true }))
      expect(await alone(again)).to.deep.equal(UNNAMED)
    })

    it('a file made in it is as unknown as before, and so is a copy', async () => {
      const kept = await given(old(1))
      expect(sourcesGivenToRun(kept)).to.deep.equal({ ...FROM_1, complete: false })
      const copy = sourcesGivenToOthers(kept)
      expect(copy).to.not.have.property('olderText')
      expect(await alone(copy, { copied: true })).to.deep.equal(UNNAMED)
    })

    it('another person’s follow-up shows to the next one who asks, and so does what they are answered', async () => {
      const rows = await followed(old(1))
      const next = await given(rows, rows, CAROL)
      expect(next).to.deep.equal(noMemory(KEPT))
      const all = [...rows, { ...ask(5), authorUserId: CAROL }, answer(6, { ...PLAIN, requestedBy: CAROL, sourcesGiven: next })]
      for (const who of [DANA, CAROL]) {
        expect(await hidden(who, settled('rec-1'), all), who).to.deep.equal([undefined, undefined, undefined])
        expect(await hidden(who, settled(), all), who).to.deep.equal([LOST, LOST, LOST])
      }
    })

    it('in an agent’s chat it goes with the older answer, which counts the agent’s own knowledge for others', async () => {
      const rows = old(1)
      rows[0] = { ...rows[0]!, appliedFilters: { kb: [{ id: 'kb-1', name: 'Plans', nodeType: 'kb', mentioned: false }] } } as Row
      const kept = await sourcesGivenBy(viewerOf(DANA, ORG), rows, rows, { ...opts, agentChat: true })
      expect(kept).to.deep.equal(noMemory(KEPT))
      const all = [...rows, ask(3), answer(4, { ...PLAIN, sourcesGiven: kept })]
      expect(await hidden(CAROL, settled('rec-1'), all)).to.deep.equal([LOST, UNCONFIRMED])
      expect(await hidden(CAROL, settled('rec-1', 'kb-1'), all)).to.deep.equal([undefined, undefined])
      const own = await redactMessagesFor(appConfig, viewerOf(DANA, ORG), all, ownerOf, { known: settled('rec-1'), whole: true, agentChat: true })
      for (const m of own) expect(m).to.not.have.property('answerHidden')
    })

    it('a page that starts after the older answers asks for them: shown while each shows, hidden while one can’t be read', async () => {
      const all = await followed([...old(1), ...old(3, { citations: [cite('rec-2')] })])
      const code = [ask(1), answer(2, { ...OLD, parts: [step('run_code'), TEXT] }), ...all.slice(2)]
      const page = async (chat: Row[] | Error, known: Readable) => {
        const rowsBefore = async (_id: string, before: number, limit: number) => {
          if (chat instanceof Error) throw chat
          return chat.filter((m) => (m.seq as number) < before).reverse().slice(0, limit)
        }
        return ((await redactMessagesFor(appConfig, viewerOf(CAROL, ORG), all.slice(-1), ownerOf, { known, rowsBefore }))[0] as { answerHidden?: unknown }).answerHidden
      }
      const open = () => settled('rec-1', 'rec-2')
      expect(await page(all, open())).to.equal(undefined)
      // Its own list says nothing of that: the chat before it does.
      expect(await page(code, open())).to.deep.equal(UNCONFIRMED)
      expect(await page(new Error('down'), open())).to.deep.equal(UNCONFIRMED)
      expect(await page(all, settled('rec-1'))).to.deep.equal(LOST)
      // A row the store has no place for: nobody can tell what came before it.
      const unplaced: Partial<Row> = { ...all.at(-1)! }
      delete unplaced.seq
      delete unplaced.sessionId
      for (const _id of [undefined, 'f00000000000000000000009']) {
        const [seen] = await redactMessagesFor(appConfig, viewerOf(CAROL, ORG), [{ ...unplaced, _id } as Row], ownerOf, { known: open(), placesOf: async () => new Map() })
        expect((seen as { answerHidden?: unknown }).answerHidden).to.deep.equal(UNCONFIRMED)
      }
    })
  })

  it('which answers name everything they read', () => {
    const named = (over: Record<string, unknown>) => namesAllItRead(answer(2, over))
    const label = (complete: boolean, ...sources: object[]) => ({ complete, sources })
    expect(named({})).to.equal(true)
    expect(named({ sourcesRead: FROM_1, parts: [{ type: 'text', content: 'x' }, step('knowledgegraph__search'), step('web_search')] })).to.equal(true)
    expect(named({ sourcesRead: FROM_1, sourcesGiven: NONE, parts: [step('knowledgegraph__navigate'), step('fetch_tools')] })).to.equal(true)
    expect(named({ sourcesRead: NONE, parts: [step('knowledgegraph__navigate')], label: label(true) })).to.equal(true)
    for (const [why, over] of Object.entries({
      'a connector action': { sourcesRead: NONE, parts: [step('jira__search')] },
      'a sub-agent': { sourcesRead: NONE, parts: [{ type: 'sub_agent' }] },
      'an engine’s work': { sourcesRead: NONE, parts: [{ type: 'engine_task' }] },
      'steps left out': { sourcesRead: NONE, activityWithheld: true },
      'a connector action beside a complete label': { sourcesRead: NONE, parts: [step('jira__search')], label: label(true) },
      'an incomplete label': { sourcesRead: FROM_1, label: label(false) },
      'an incomplete list': { sourcesRead: { recordIds: ['rec-1'], complete: false } },
      'a live item': { sourcesRead: { recordIds: ['live:1'], complete: true } },
      'a listing from before its folders were named': { sourcesRead: FROM_1, parts: [step('knowledgegraph__navigate')] },
      'the same from a table': { sourcesRead: FROM_1, sourcesGiven: null, parts: [step('knowledgegraph__search_entities')] },
      'a search by people from before those it lists were told apart': { sourcesRead: FROM_1, parts: [{ ...step('knowledgegraph__search'), args: '{"query":"plans","people":[{"person":"Priya"}]}' }] },
      'a search that recorded nothing': { parts: [step('knowledgegraph__search')] },
      'a citation with no list': { citations: [cite('rec-1')] },
      'a copy with no label': { copied: true, sourcesRead: NONE },
      'a stopped answer': { status: 'stopped', sourcesRead: NONE },
      'a failure': { messageType: 'error', sourcesRead: NONE },
      'a stopped copy': { status: 'stopped', copied: true, sourcesRead: { ...NONE, callsCounted: true } },
    }))
      expect(named(over), why).to.equal(false)
  })
})
