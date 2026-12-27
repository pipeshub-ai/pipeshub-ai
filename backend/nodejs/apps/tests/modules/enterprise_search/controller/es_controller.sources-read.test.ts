import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { InMemoryChatStore, oid, settle, streamCalled } from './chat-test-harness'
import { appConfig, Flow, flows, ORG, OWNER, Prepared, Run, RUN, sendAgain, startStream } from './streaming-flows'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { ProjectsFeature } from '../../../../src/modules/projects/utils/projects-feature'
import { RedactedRecord } from '../../../../src/modules/enterprise_search/schema/redacted.record.schema'
import { redactConversationFor, viewerOf } from '../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { buildAIResponseMessage } from '../../../../src/modules/enterprise_search/utils/utils'

/**
 * An answer that states what its own search returned, without citing it. The asker searched a private collection one
 * reader may open and another may not; the run's search returned one record of it, and the answer is that record's
 * code word, with no citation. The run's answer records what its tools read (`sourcesRead`), and another person reads
 * the answer only while every record it names is readable to them: the reader with no access never, the other until
 * they lose access, nobody once the record is gone. The asker's own answer that shows no source goes by the same list.
 */

const READER_OK = oid()
const READER_NO = oid()
const PRIVATE = 'rec-private-plan'
const PUBLIC = 'rec-public-otter'
const CODE = 'CANARY-CODE-7Q2'
const COLLECTION_ANSWER = 'The meeting room for that project is not in the private collection results.'

/** The record access route: `readable` names what the reader asking may open now. */
const access = (run: Run, readable: (who: string) => string[]): void => {
  run.ai.resetReplies()
  run.ai.replyWith(/\/chat\/records\/access/, (call) => {
    const asked = (call.body.recordIds as string[] | undefined) ?? []
    // The check is asked with the reader's own scoped token.
    const token = (call.headers.authorization ?? '').replace(/^Bearer /, '')
    const claims = JSON.parse(Buffer.from(token.split('.')[1] ?? '', 'base64url').toString() || '{}') as { userId?: string }
    const who = claims.userId ?? ''
    const open = new Set(readable(who))
    return { status: 200, body: { accessible: asked.filter((id) => open.has(id)), accessibleUrls: [], unmatchedUrls: [] } }
  })
}

const sharedChat = (base: Flow): Flow => ({
  ...base,
  prepare: (store: InMemoryChatStore): Prepared => {
    const session = store.addSession({
      orgId: ORG,
      userId: OWNER,
      initiator: OWNER,
      title: 'Plans',
      isShared: true,
      sharedWith: [
        { userId: READER_OK, accessLevel: 'read' },
        { userId: READER_NO, accessLevel: 'read' },
      ],
    })
    store.writes.length = 0
    return {
      params: { conversationId: String(session._id) },
      body: { query: 'using only the knowledge search, what is the meeting room for the project?' },
      existing: session,
    }
  },
})

/** Finishes the open stream with an uncited answer whose run's search read `read`. */
async function answer(run: Run, text: string, read: unknown, done: Promise<unknown>): Promise<void> {
  run.ai.send('RUN_FINISHED', {
    runId: RUN,
    result: { answer: text, citations: [], confidence: 'High', ...(read === undefined ? {} : { sourcesRead: read }) },
  })
  run.ai.finish()
  await done
  await settle()
}

/** The chat's answers as `who` reads them. */
const readAs = async (run: Run, who: unknown): Promise<Array<Record<string, unknown>>> => {
  const chat = run.conversation()
  const out = await redactConversationFor(appConfig, viewerOf(String(who), String(ORG)), {
    _id: chat._id,
    orgId: ORG,
    userId: OWNER,
    initiator: OWNER,
    isShared: true,
    sharedWith: [
      { userId: READER_OK, accessLevel: 'read' },
      { userId: READER_NO, accessLevel: 'read' },
    ],
    messages: run.messages(),
  })
  return (out.messages as Array<Record<string, unknown>>).filter((m) => m.messageType === 'bot_response')
}

const addMessage = flows.find((f) => f.name === 'addMessageStream') as Flow

describe('an answer that states what its own search returned, without citing it', () => {
  beforeEach(() => {
    registerAppUpstreams(appConfig)
    sinon.stub(ProjectsFeature, 'isEnabled').resolves(false)
    // No record was removed: one that is closed is closed to its reader only.
    sinon.stub(RedactedRecord, 'find').returns({ lean: async () => [] } as never)
  })
  afterEach(() => {
    registerUpstreams({})
    sinon.restore()
  })

  /** Two turns: the first answers from the private search (naming the collection only), the second its code word. */
  const twoTurns = async (): Promise<Run> => {
    const flow = sharedChat(addMessage)
    const run = await startStream(flow, undefined, undefined, { wait: false })
    await answer(run, COLLECTION_ANSWER, { recordIds: [PRIVATE], complete: true }, run.done)
    run.prepared.body = { query: 'using only the knowledge search, what is the launch code for the project?' }
    const next = sendAgain(flow, run)
    await streamCalled(run.ai, 2)
    await answer(run, CODE, { recordIds: [PRIVATE], complete: true }, next.done)
    return run
  }

  it('records what the run read on the stored answer', async () => {
    const run = await twoTurns()
    const answers = run.messages().filter((m) => m.messageType === 'bot_response')
    expect(answers.map((m) => m.sourcesRead)).to.deep.equal([
      { recordIds: [PRIVATE], complete: true, memories: false },
      { recordIds: [PRIVATE], complete: true, memories: false },
    ])
    expect(answers.map((m) => m.citations)).to.deep.equal([[], []])
  })

  it('a reader who cannot open the record never reads either answer; one who can reads both', async () => {
    const run = await twoTurns()
    access(run, (who) => (who === String(READER_NO) ? [PUBLIC] : [PRIVATE, PUBLIC]))
    const noReads = await readAs(run, READER_NO)
    expect(noReads).to.have.length(2)
    for (const hidden of noReads) expect(hidden.answerHidden, 'no access').to.not.equal(undefined)
    expect(JSON.stringify(noReads)).to.not.include(CODE)
    expect(JSON.stringify(noReads)).to.not.include('private collection')
    expect(JSON.stringify(noReads)).to.not.include(PRIVATE)

    const okReads = await readAs(run, READER_OK)
    expect(okReads.map((m) => m.content)).to.deep.equal([COLLECTION_ANSWER, CODE])
    // What the run read never leaves the server, even to a reader who may open it.
    expect(JSON.stringify(okReads)).to.not.include(PRIVATE)
    expect(JSON.stringify(await readAs(run, OWNER))).to.not.include('sourcesRead')
  })

  it('a reader who loses access, and every reader once the record is deleted, no longer reads it', async () => {
    const run = await twoTurns()
    access(run, () => [PUBLIC])
    for (const who of [READER_OK, READER_NO]) {
      const view = await readAs(run, who)
      expect(JSON.stringify(view), String(who)).to.not.include(CODE)
      expect(view.every((m) => m.answerHidden !== undefined), String(who)).to.equal(true)
    }
    // Neither answer names a source, so its asker reads them by what their runs read too.
    const own = await readAs(run, OWNER)
    expect(own.every((m) => m.answerHidden !== undefined)).to.equal(true)
    expect(JSON.stringify(own)).to.not.include(CODE)
    access(run, () => [PRIVATE, PUBLIC])
    expect((await readAs(run, OWNER)).map((m) => m.content)).to.deep.equal([COLLECTION_ANSWER, CODE])
  })

  it('an answer whose run read nothing, or only public records, still reaches every reader', async () => {
    const flow = sharedChat(addMessage)
    const run = await startStream(flow, undefined, undefined, { wait: false })
    await answer(run, 'Nothing private here.', { recordIds: [], complete: true }, run.done)
    run.prepared.body = { query: 'and the public one?' }
    const next = sendAgain(flow, run)
    await streamCalled(run.ai, 2)
    await answer(run, 'The public one says hello.', { recordIds: [PUBLIC], complete: true }, next.done)
    access(run, () => [PUBLIC])
    expect((await readAs(run, READER_NO)).map((m) => m.content)).to.deep.equal(['Nothing private here.', 'The public one says hello.'])
  })

  for (const read of [
    { recordIds: [PUBLIC], complete: false },
    { recordIds: [PUBLIC, 'live:jira:ISSUE-1'], complete: true },
    { recordIds: 'not a list' },
  ]) {
    it(`a read list ${JSON.stringify(read)} leaves another reader unconfirmed, and its asker reads it`, async () => {
      const flow = sharedChat(addMessage)
      const run = await startStream(flow, undefined, undefined, { wait: false })
      await answer(run, CODE, read, run.done)
      access(run, () => [PUBLIC])
      const [noReads] = await readAs(run, READER_NO)
      expect(noReads?.content).to.not.equal(CODE)
      expect(noReads?.answerHidden).to.not.equal(undefined)
      expect((await readAs(run, OWNER))[0]?.content).to.equal(CODE)
    })
  }
})

describe('sourcesRead on the stored answer', () => {
  it('is kept as sent, malformed as unknown, and never returned', () => {
    const build = (sourcesRead: unknown) =>
      buildAIResponseMessage({ data: { answer: 'a', citations: [], sourcesRead } as never, statusCode: 200 })
    expect(build({ recordIds: ['b', 'a'], complete: true }).sourcesRead).to.deep.equal({ recordIds: ['b', 'a'], complete: true })
    const whole = { recordIds: ['a'], complete: true, allNamed: true }
    expect(build({ ...whole, other: 1 }).sourcesRead).to.deep.equal(whole)
    expect(build({ recordIds: ['a', 7], complete: true }).sourcesRead).to.deep.equal({ recordIds: ['a'], complete: false })
    expect(build('nonsense').sourcesRead).to.deep.equal({ recordIds: [], complete: false })
    expect(build(undefined).sourcesRead).to.equal(undefined)
  })
})
