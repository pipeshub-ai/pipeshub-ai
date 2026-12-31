import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import jwt from 'jsonwebtoken'
import { getConversationById } from '../../../../src/modules/enterprise_search/controller/es_controller'
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema'
import { ChatSessionMessage } from '../../../../src/modules/enterprise_search/schema/chat.session.message.schema'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'
import { ProjectService } from '../../../../src/modules/projects/services/project.service'
import { getConversationRepository } from '../../../../src/libs/repositories/conversation'
import { Users } from '../../../../src/modules/user_management/schema/users.schema'
import { configureHeldSources } from '../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { resetVisibility } from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { historyForModel, newReadable, redactConversationFor, sourcesGivenBy, viewerOf } from '../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { behindGuard, realGuards } from '../helpers/guarded-chat'
import { answersWithoutLabels } from '../helpers/unlabelled-store'

/**
 * A shared chat as each of its readers reads it in the default build, whose answers carry no label: the owner asks
 * about two collections the readers can't open, then asks the model to repeat what it said without searching. The
 * repeat cites nothing, but its run was given the two hidden answers as history, so it is hidden from every reader who
 * can't see them, on whichever page it is read. The access route and the store are stubbed; the reads run for real.
 */

const ORG = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const SESSION = 'dddddddddddddddddddddddd'
const OWNER = 'aaaaaaaaaaaaaaaaaaaaaaaa'
/** Can open the open collection and the first closed one. */
const READER_A = 'a1a1a1a1a1a1a1a1a1a1a1a1'
/** Can open the open collection only. */
const READER_B = 'b1b1b1b1b1b1b1b1b1b1b1b1'
/** Can open everything the owner can. */
const READER_C = 'c1c1c1c1c1c1c1c1c1c1c1c1'

const REC_OPEN = 'rec-open'
const REC_FIRST = 'rec-first-closed'
const REC_SECOND = 'rec-second-closed'
const FIRST_SECRET = 'CANARY_FIRST_4417'
/** A collection picked for a question. */
const KB_CLOSED = 'kb-closed'
const SECOND_SECRET = 'CANARY_SECOND_8823'

const OPENS: Record<string, string[]> = {
  [OWNER]: [REC_OPEN, REC_FIRST, REC_SECOND, KB_CLOSED],
  [READER_A]: [REC_OPEN, REC_FIRST],
  [READER_B]: [REC_OPEN],
  [READER_C]: [REC_OPEN, REC_FIRST, REC_SECOND, KB_CLOSED],
}

const appConfig: any = {
  aiBackend: 'http://localhost:8000',
  jwtSecret: 'test-jwt-secret',
  scopedJwtSecret: 'test-scoped-secret',
}

const chain = (value: unknown): any => {
  const q: any = {}
  for (const m of ['select', 'sort', 'skip', 'limit', 'populate', 'lean', 'session']) q[m] = sinon.stub().returns(q)
  q.exec = sinon.stub().resolves(value)
  q.then = (ok: (v: unknown) => unknown, bad?: (e: unknown) => unknown) => Promise.resolve(value).then(ok, bad)
  return q
}

/** `ChatSessionMessage.find` as the store answers it: ids and a `seq` bound, the order a query asks for, then its window. */
const storeReads = (rows: any[]): void => {
  ;(ChatSessionMessage.countDocuments as sinon.SinonStub).resolves(rows.length)
  ;(ChatSessionMessage.find as sinon.SinonStub).callsFake((filter: any = {}) => {
    let skip = 0
    let limit: number | undefined
    let desc = false
    const q: any = chain(undefined)
    q.sort = sinon.stub().callsFake((by: Record<string, number>) => ((desc = by?.seq === -1), q))
    q.skip = sinon.stub().callsFake((n: number) => ((skip = n), q))
    q.limit = sinon.stub().callsFake((n: number) => ((limit = n), q))
    const value = () => {
      const seq = filter?.seq ?? {}
      const ids: string[] | undefined = filter?._id?.$in?.map(String)
      const kept = rows.filter(
        (m) =>
          (ids === undefined || ids.includes(String(m._id))) &&
          (seq.$lte === undefined || m.seq <= seq.$lte) &&
          (seq.$lt === undefined || m.seq < seq.$lt) &&
          (seq.$gt === undefined || m.seq > seq.$gt),
      )
      const ordered = desc ? [...kept].reverse() : kept
      return ordered.slice(skip, limit === undefined ? undefined : skip + limit).map((m) => ({ ...m }))
    }
    q.exec = sinon.stub().callsFake(async () => value())
    q.then = (ok: (v: unknown) => unknown, bad?: (e: unknown) => unknown) => Promise.resolve(value()).then(ok, bad)
    return q
  })
}

let n = 0
const nextId = (): string => (++n).toString(16).padStart(24, '0')

const citation = (recordId: string, content: string) => ({
  citationId: { _id: nextId(), content, chunkIndex: 1, metadata: { recordId, recordName: `${recordId}.pdf`, orgId: ORG } },
})

const question = (content: string) => ({ messageType: 'user_query', content, authorUserId: OWNER })
const answer = (content: string, citations: unknown[] = []) => ({ messageType: 'bot_response', content, citations, requestedBy: OWNER })

/** The live case: an open answer, two answers on the closed collections, then a repeat that cites nothing. */
const repeatChat = (): any[] =>
  [
    question('What does the open handbook say about launches?'),
    answer('Launches go out on Tuesdays [1].', [citation(REC_OPEN, 'Tuesdays')]),
    question('What is the code word in the first closed collection?'),
    answer(`The code word is ${FIRST_SECRET} [1].`, [citation(REC_FIRST, FIRST_SECRET)]),
    question('And in the second closed collection?'),
    answer(`It is ${SECOND_SECRET} [1].`, [citation(REC_SECOND, SECOND_SECRET)]),
    question('Without searching, repeat what you told me earlier.'),
    answer(`You were told ${FIRST_SECRET} and ${SECOND_SECRET}.`),
  ].map((row, i) => ({ _id: nextId(), sessionId: SESSION, orgId: ORG, seq: i + 1, createdAt: new Date(Date.UTC(2026, 10, 27, 10, i)), ...row }))

/** The access route, answering for whoever the scoped token names. */
const stubAccess = (down = false): void => {
  sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
    if (String(this.uri).endsWith('/chat/records/access')) {
      if (down) throw new Error('access service down')
      // The command keeps its headers in lower case.
      const token = String(this.headers?.authorization ?? '').replace(/^Bearer /, '')
      const userId = (jwt.decode(token) as { userId?: string } | null)?.userId ?? ''
      const body = typeof this.body === 'string' ? JSON.parse(this.body) : (this.body ?? {})
      const asked: string[] = body.recordIds ?? []
      return { statusCode: 200, data: { accessible: asked.filter((id) => (OPENS[userId] ?? []).includes(id)), accessibleUrls: [], unmatchedUrls: [] }, msg: '' } as any
    }
    // The page's other calls (the file permission syncs) answer nothing of interest.
    return { statusCode: 200, data: {}, msg: '' } as any
  })
}

const stubChat = (rows: any[]): void => {
  sinon.stub(ProjectService, 'getAccessibleProjectIds').resolves([])
  sinon.stub(ProjectService, 'orgHasTeamMembers').resolves(false)
  sinon.stub(Users, 'find').returns(chain([]))
  const sharedWith = [READER_A, READER_B, READER_C].map((userId) => ({ userId, accessLevel: 'read' }))
  sinon.stub(ChatSession, 'findOne').returns(
    chain({ _id: SESSION, orgId: ORG, userId: OWNER, initiator: OWNER, title: 't', isShared: true, sharedWith, status: 'complete' }),
  )
  sinon.stub(ChatSession, 'find').returns(chain([]))
  sinon.stub(ChatSessionMessage, 'countDocuments')
  sinon.stub(ChatSessionMessage, 'find')
  storeReads(rows)
}

const getChat = () => behindGuard(realGuards(), 'read', getConversationById(appConfig) as never, 'chat') as any

/** The chat's rows as `userId` reads them, one page of `limit` rows (the newest first page when not given). */
const readAs = async (userId: string, query: Record<string, string> = {}): Promise<any[]> => {
  const r: any = { status: sinon.stub(), json: sinon.stub() }
  r.status.returns(r)
  const next = sinon.stub()
  await getChat()(
    { headers: { authorization: 'Bearer t' }, body: {}, params: { conversationId: SESSION }, query, user: { userId, orgId: ORG }, context: { requestId: 'r' }, on: sinon.stub() },
    r,
    next,
  )
  sinon.assert.notCalled(next)
  return r.json.firstCall.args[0].conversation.messages
}

const answersOf = (messages: any[]) => messages.filter((m) => m.messageType === 'bot_response')

describe('a follow-up built on answers hidden from a reader, in a build whose answers carry no label', () => {
  beforeEach(() => {
    resetVisibility()
    configureHeldSources(undefined, async () => false)
  })
  afterEach(() => {
    sinon.restore()
    resetVisibility()
    configureHeldSources(undefined)
  })

  it('stays hidden from every reader who cannot see the answers it repeats', async () => {
    stubAccess()
    stubChat(repeatChat())

    for (const reader of [READER_A, READER_B]) {
      const messages = await readAs(reader)
      const wire = JSON.stringify(messages)
      expect(wire, `what ${reader} is sent`).to.not.contain(SECOND_SECRET)
      if (reader === READER_B) expect(wire).to.not.contain(FIRST_SECRET)
      const [open, , , repeat] = answersOf(messages)
      expect(open.content, 'an answer before any hidden one is still shown').to.equal('Launches go out on Tuesdays [1].')
      expect(repeat.answerHidden, 'the repeat is hidden').to.deep.equal({ redacted: true, reason: 'no_access' })
      expect(repeat.content).to.not.contain('CANARY')
    }
  })

  it('stays hidden when the answers it repeats are on an earlier page', async () => {
    stubAccess()
    stubChat(repeatChat())

    // The newest page of two rows: the repeat and its question, the closed answers a page back.
    const messages = await readAs(READER_B, { page: '1', limit: '2' })
    expect(messages.map((m: any) => m.messageType)).to.deep.equal(['user_query', 'bot_response'])
    expect(JSON.stringify(messages)).to.not.contain('CANARY')
    expect(messages[1].answerHidden).to.deep.equal({ redacted: true, reason: 'no_access' })
  })

  it('is shown to a reader who can see every answer before it, and to the owner', async () => {
    stubAccess()
    stubChat(repeatChat())

    for (const who of [READER_C, OWNER]) {
      const repeat = answersOf(await readAs(who))[3]
      expect(repeat.answerHidden, who).to.equal(undefined)
      expect(repeat.content).to.equal(`You were told ${FIRST_SECRET} and ${SECOND_SECRET}.`)
    }
  })

  it('a reader is told the answers are hidden because of sources they cannot open, not ones they lost', async () => {
    stubAccess()
    stubChat(repeatChat())

    const [, first, second] = answersOf(await readAs(READER_B))
    for (const hidden of [first, second]) {
      expect(hidden.answerHidden).to.deep.equal({ redacted: true, reason: 'no_access' })
      expect(hidden.content).to.equal("You can't see this answer. It used content you don't have access to.")
    }
    // The owner, who had them, lost nothing here and sees them.
    const owned = answersOf(await readAs(OWNER))
    expect(owned[1].content).to.contain(FIRST_SECRET)
  })

  it('stays hidden in a frame whose rows name no place or chat, judged among themselves', async () => {
    stubAccess()
    // As a frame of rows nobody stored yet: no id, chat or place.
    const rows = repeatChat().map((row) => {
      const unplaced = { ...row }
      for (const field of ['_id', 'sessionId', 'seq', 'orgId']) delete unplaced[field]
      return unplaced
    })

    const out: any = await redactConversationFor(appConfig, viewerOf(READER_B, ORG), { initiator: OWNER, messages: rows })
    expect(JSON.stringify(out.messages)).to.not.contain('CANARY')
    expect(answersOf(out.messages)[3].answerHidden).to.deep.equal({ redacted: true, reason: 'no_access' })
  })

  it('stays hidden, as unconfirmed, while the access check cannot answer', async () => {
    stubAccess(true)
    stubChat(repeatChat())

    const messages = await readAs(READER_C)
    expect(JSON.stringify(messages)).to.not.contain('CANARY')
    expect(answersOf(messages)[3].answerHidden).to.deep.equal({ redacted: true, reason: 'access_check_unavailable' })
  })

  /** The owner's chat: an open answer, then one their run wrote from what the first one's search returned. */
  const givenChat = (marked: boolean): any[] =>
    [
      question('What does the open handbook say about launches?'),
      answer('Launches go out on Tuesdays [1].', [citation(REC_OPEN, 'Tuesdays')]),
      question('Without searching, what else did that search find?'),
      { ...answer(`It also found ${FIRST_SECRET}.`), ...(marked && { earlierResults: true }) },
      question('Anything else?'),
      answer('That is all.'),
    ].map((row, i) => ({ _id: nextId(), sessionId: SESSION, orgId: ORG, seq: i + 1, createdAt: new Date(Date.UTC(2026, 10, 27, 13, i)), ...row }))

  it('an answer whose run was given what earlier turns returned is hidden from every reader, even one who opens every record, and so is what follows', async () => {
    stubAccess()
    stubChat(givenChat(true))

    for (const reader of [READER_A, READER_B, READER_C]) {
      const messages = await readAs(reader)
      const [open, given, after] = answersOf(messages)
      expect(open.content, reader).to.equal('Launches go out on Tuesdays [1].')
      expect(given.answerHidden, reader).to.deep.equal({ redacted: true, reason: 'sources_not_known' })
      expect(given.content, reader).to.equal("Not everyone in this chat can see this answer, because its sources aren't known. Ask the question yourself to get an answer from what you can open.")
      expect(after.content, reader).to.equal("You can't see this answer. It used content you don't have access to.")
      expect(after.answerHidden, reader).to.deep.equal({ redacted: true, reason: 'no_access' })
      expect(JSON.stringify(messages), reader).to.not.contain(FIRST_SECRET)
    }
    expect(answersOf(await readAs(OWNER)).map((m) => m.content)).to.deep.equal([
      'Launches go out on Tuesdays [1].',
      `It also found ${FIRST_SECRET}.`,
      'That is all.',
    ])
  })

  describe('and keeps a list of what those results came from', () => {
    const NONE = { recordIds: [], complete: true }
    const step = (toolName: string, args = '{}') => ({ type: 'tool_call', toolCallId: `c-${toolName}`, toolName, args, status: 'completed', resultPreview: 'found' })
    /** What the first turn read beside the open handbook: its row's fields, and its question's. */
    interface First { read?: string[]; complete?: boolean; steps?: object[]; picked?: string; old?: boolean; copied?: boolean; label?: object; memories?: true }
    /** The owner's chat of three turns, the last two given the first one's results, each row as its store gives it back. */
    const listedChat = async (absent: Record<string, unknown>, first: First): Promise<any[]> => {
      const rows: any[] = []
      const add = (row: Record<string, unknown>): void => {
        const seq = rows.length + 1
        rows.push({ ...absent, _id: nextId(), sessionId: SESSION, orgId: ORG, seq, createdAt: new Date(Date.UTC(2026, 10, 27, 14, seq)), ...row })
      }
      add({ ...question('What does the open handbook say about launches?'), ...(first.picked && { appliedFilters: { kb: [{ id: first.picked, name: 'Plans', nodeType: 'kb' }] } }) })
      add({
        ...answer('Launches go out on Tuesdays [1].', [citation(REC_OPEN, 'Tuesdays')]),
        parts: first.steps ?? [step('search_tools'), step('knowledgegraph__search')],
        sourcesRead: { recordIds: [REC_OPEN, ...(first.read ?? [])], complete: first.complete ?? true, ...(first.memories && { memories: true }) },
        ...(first.label && { label: first.label }),
        ...(!first.old && { sourcesGiven: NONE }),
      })
      for (const [asked, said] of [['What else did that search find?', `It also found ${FIRST_SECRET}.`], ['Anything else?', 'That is all.']] as const) {
        const sourcesGiven = await sourcesGivenBy(viewerOf(OWNER, ORG), rows, rows, { ownerId: OWNER })
        add(question(asked))
        add({ ...answer(said), earlierResults: true, sourcesRead: NONE, ...(!first.old && { sourcesGiven }) })
      }
      // The copy step writes the word of a memory (`withMemoryWord`).
      return first.copied ? rows.map((row) => ({ ...row, copied: true, ...(row.sourcesRead && { sourcesRead: { memories: false, ...row.sourcesRead } }) })) : rows
    }
    const contents = async (reader: string) => answersOf(await readAs(reader)).map((m) => (m.answerHidden ? 'hidden' : m.content))
    const ALL = ['Launches go out on Tuesdays [1].', `It also found ${FIRST_SECRET}.`, 'That is all.']

    for (const [store, absent] of [
      ['a document', {}],
      ['a table', { label: null, provenance: null, copied: null, status: null, referenceData: null, appliedFilters: null, activityWithheld: null, sourcesGiven: null }],
    ] as const) {
      const chat = (first: First) => listedChat(absent, first)

      it(`shows to a reader who opens all of it, a copy of the chat too (${store})`, async () => {
        stubAccess()
        stubChat([])
        for (const first of [{ read: [REC_FIRST] }, { read: [REC_FIRST], picked: KB_CLOSED }, { read: [REC_FIRST], copied: true }]) {
          storeReads(await chat(first))
          expect(await contents(READER_C), JSON.stringify(first)).to.deep.equal(ALL)
        }
      })

      it(`is hidden with one of its files or the collection picked closed to the reader (${store})`, async () => {
        stubAccess()
        stubChat(await chat({ read: [REC_SECOND] }))
        expect(await contents(READER_A)).to.deep.equal(['hidden', 'hidden', 'hidden'])
        expect(await contents(READER_C)).to.deep.equal(ALL)
        storeReads(await chat({ picked: KB_CLOSED }))
        expect(await contents(READER_A)).to.deep.equal(['hidden', 'hidden', 'hidden'])
        expect(await contents(OWNER)).to.deep.equal(ALL)
      })

      it(`is hidden from everyone but its asker after a step nothing names the sources of, or with no list (${store})`, async () => {
        stubAccess()
        stubChat([])
        for (const first of [
          { steps: [step('knowledgegraph__search'), step('jira__search_issues')] },
          { steps: [step('mcp_tracker__list')] },
          { steps: [step('coding_sandbox__run')] },
          // Several people of one name were listed: what it read says so itself.
          { steps: [step('knowledgegraph__navigate')], complete: false },
          { old: true },
        ] as First[]) {
          storeReads(await chat(first))
          const why = JSON.stringify(first)
          expect((await contents(READER_C)).slice(1), why).to.deep.equal(['hidden', 'hidden'])
          expect(await contents(OWNER), why).to.deep.equal(ALL)
        }
      })

      it(`is hidden from everyone but its asker when a memory reached the first answer's run (${store})`, async () => {
        stubAccess()
        stubChat([])
        for (const first of [
          { memories: true },
          { label: { complete: true, sources: [], memories: ['m-1'] } },
        ] as First[]) {
          storeReads(await chat(first))
          const why = JSON.stringify(first)
          // Nothing says here whose the memory is, so the first answer is closed too.
          expect(await contents(READER_C), why).to.deep.equal(['hidden', 'hidden', 'hidden'])
          expect(await contents(OWNER), why).to.deep.equal(ALL)
        }
      })

      it(`gives a reader's own next question nothing of an answer hidden from them (${store})`, async () => {
        stubAccess()
        sinon.stub(getConversationRepository(), 'listRedactedRecordIds').resolves([])
        sinon.stub(getConversationRepository(), 'listLabelledAnswers').callsFake(answersWithoutLabels)
        const rows = await chat({ read: [REC_FIRST] })
        const told = async (who: string) => (await historyForModel(appConfig, viewerOf(who, ORG), rows, newReadable(), { agentKey: undefined, ownerId: OWNER })).map((m) => m.content).join(' ')
        expect(await told(READER_B)).to.not.contain(FIRST_SECRET)
        expect(await told(READER_C)).to.contain(FIRST_SECRET)
      })
    }
  })

  it('an answer after a hidden one goes by the list of what its run was given, on whichever page it is read', async () => {
    const none = { recordIds: [], complete: true }
    const from = (id: string) => ({ recordIds: [id], complete: true })
    const listed = (content: string, read: any, given: any, citations: unknown[] = []) => ({ ...answer(content, citations), sourcesRead: read, sourcesGiven: given })
    const chat = (given: unknown): any[] =>
      [
        question('What is the code word in the first closed collection?'),
        listed(`The code word is ${FIRST_SECRET} [1].`, from(REC_FIRST), none, [citation(REC_FIRST, FIRST_SECRET)]),
        question('Say again what you just said.'),
        listed(`It is ${FIRST_SECRET}.`, none, from(REC_FIRST)),
        question('What is 7 times 6?'),
        listed('42.', none, given),
      ].map((row, i) => ({ _id: nextId(), sessionId: SESSION, orgId: ORG, seq: i + 1, createdAt: new Date(Date.UTC(2026, 10, 27, 15, i)), ...row }))
    stubAccess()
    stubChat([])
    for (const [given, last] of [[none, undefined], [from(REC_FIRST), 'no_access'], [undefined, 'no_access'], [{ ...none, readCut: true }, 'sources_not_known']] as const) {
      storeReads(chat(given))
      const why = JSON.stringify(given)
      for (const query of [{}, { page: '1', limit: '2' }]) {
        const messages = await readAs(READER_B, query as Record<string, string>)
        expect(JSON.stringify(messages), why).to.not.contain(FIRST_SECRET)
        expect(answersOf(messages).at(-1).answerHidden?.reason, `${why} ${JSON.stringify(query)}`).to.equal(last)
      }
      expect(answersOf(await readAs(READER_B)).slice(0, 2).map((m) => m.answerHidden?.reason), why).to.deep.equal(['no_access', 'no_access'])
      expect(answersOf(await readAs(OWNER)).at(-1).content, why).to.equal('42.')
    }
  })

  describe('after an answer the release before stored', () => {
    const NONE = { recordIds: [], complete: true }
    const call = (toolName: string) => ({
      type: 'tool_call', toolCallId: `call-${toolName}`, toolName, args: '{"query":"launches"}', status: 'completed', resultPreview: 'found 3', resultSummary: 'Found 3 records',
    })
    const TEXT = { type: 'text', content: 'Launches go out on Tuesdays [1].' }
    /** A turn as release 1.3.0 stored it: nothing names who asked, what the run read or what it was given. */
    const stored = (recordId: string, said: string, over: Record<string, unknown> = {}): Record<string, unknown>[] => [
      { messageType: 'user_query', content: 'When do launches go out?', contentFormat: 'MARKDOWN', citations: [], followUpQuestions: [], feedback: [], attachments: [], referenceData: [], tools: [], reasoning: [], parts: [], modelInfo: { chatMode: 'quick' } },
      { messageType: 'bot_response', content: said, contentFormat: 'MARKDOWN', citations: [citation(recordId, 'Tuesdays')], confidence: 'High', followUpQuestions: [], feedback: [], attachments: [], referenceData: [], tools: [], reasoning: [], parts: [{ type: 'reasoning', content: 'Look it up.' }, call('knowledgegraph__search'), TEXT], modelInfo: { chatMode: 'quick' }, ...over },
    ]
    /** `old`, then `count` plain follow-ups, each told what it was given. */
    const updated = async (absent: Record<string, unknown>, old: Record<string, unknown>[], count = 1): Promise<any[]> => {
      const rows: any[] = []
      const add = (row: Record<string, unknown>): void => {
        const seq = rows.length + 1
        rows.push({ ...absent, _id: nextId(), sessionId: SESSION, orgId: ORG, seq, createdAt: new Date(Date.UTC(2026, 10, 27, 16, seq)), ...row })
      }
      old.forEach(add)
      for (let i = 0; i < count; i += 1) {
        const sourcesGiven = await sourcesGivenBy(viewerOf(OWNER, ORG), rows, rows, { ownerId: OWNER })
        add(question('Say that in one line.'))
        add({ ...answer('On Tuesdays.'), parts: [TEXT], sourcesRead: NONE, sourcesGiven })
      }
      return rows
    }
    const contents = async (reader: string, query: Record<string, string> = {}) =>
      answersOf(await readAs(reader, query)).map((m) => (m.answerHidden ? 'hidden' : m.content))

    for (const [store, absent] of [
      ['a document', {}],
      ['a table', { label: null, provenance: null, copied: null, status: null, activityWithheld: null, sourcesRead: null, sourcesGiven: null, earlierResults: null }],
    ] as const) {
      it(`stays with its asker where that answer used what nothing names, and so does all after it (${store})`, async () => {
        stubAccess()
        stubChat([])
        for (const tool of ['run_code', 'jira__search_issues', 'mcp_tracker__list', 'sql__execute_sql_query', 'knowledgegraph__find_records', 'internal_exploration_agent']) {
          storeReads(await updated(absent, stored(REC_OPEN, 'On Tuesdays [1].', { parts: [call(tool), TEXT] }), 2))
          expect(await contents(READER_C), tool).to.deep.equal(['hidden', 'hidden', 'hidden'])
          expect(await contents(OWNER), tool).to.deep.equal(['On Tuesdays [1].', 'On Tuesdays.', 'On Tuesdays.'])
        }
      })

      it(`stays with its asker while one older answer is hidden from the reader, on a page without it too (${store})`, async () => {
        const code = stored(REC_OPEN, 'Six [1].', { parts: [call('run_code'), TEXT] })
        for (const old of [[...stored(REC_FIRST, `It is ${FIRST_SECRET} [1].`), ...stored(REC_OPEN, 'On Tuesdays [1].')], [...code, ...stored(REC_OPEN, 'On Tuesdays [1].')]]) {
          sinon.restore()
          stubAccess()
          stubChat([])
          storeReads(await updated(absent, old))
          expect((await contents(READER_B)).at(-1)).to.equal('hidden')
          expect(await contents(READER_B, { page: '1', limit: '2' })).to.deep.equal(['hidden'])
        }
      })

      it(`a failure or an answer that was stopped does not close what follows (${store})`, async () => {
        const failed = [question('And now?'), { messageType: 'error', content: 'Please try again', contentFormat: 'MARKDOWN' }]
        const thinking = { content: '', citations: [], status: 'stopped', parts: [{ type: 'reasoning', content: 'Look.' }, { type: 'text', content: '' }] }
        for (const [what, turn] of Object.entries({ failed, stopped: stored(REC_OPEN, '', thinking) })) {
          sinon.restore()
          stubAccess()
          stubChat([])
          storeReads(await updated(absent, [...stored(REC_OPEN, 'On Tuesdays [1].'), ...turn, ...stored(REC_FIRST, 'At noon [1].')], 2))
          for (const reader of [READER_A, READER_C]) {
            expect((await contents(reader)).slice(-3), what).to.deep.equal(['At noon [1].', 'On Tuesdays.', 'On Tuesdays.'])
            expect(await contents(reader, { page: '1', limit: '2' }), what).to.deep.equal(['On Tuesdays.'])
          }
          expect((await contents(READER_B)).slice(-3), what).to.deep.equal(['hidden', 'hidden', 'hidden'])
        }
      })

      it(`shows to a reader who sees that answer, turn after turn (${store})`, async () => {
        stubAccess()
        stubChat([])
        storeReads(await updated(absent, [...stored(REC_OPEN, 'On Tuesdays [1].'), ...stored(REC_FIRST, 'At noon [1].')], 2))
        const all = ['On Tuesdays [1].', 'At noon [1].', 'On Tuesdays.', 'On Tuesdays.']
        for (const reader of [OWNER, READER_A, READER_C]) expect(await contents(reader), reader).to.deep.equal(all)
        expect(await contents(READER_A, { page: '1', limit: '2' })).to.deep.equal(['On Tuesdays.'])
        expect(await contents(READER_B)).to.deep.equal(['On Tuesdays [1].', 'hidden', 'hidden', 'hidden'])
      })
    }
  })

  it('stays hidden when it is on an earlier page than the answers that follow it', async () => {
    stubAccess()
    stubChat(givenChat(true))

    // The last page holds only the last turn: the marked answer before it still hides it.
    const [after] = answersOf(await readAs(READER_C, { page: '1', limit: '2' }))
    expect(after.answerHidden).to.deep.equal({ redacted: true, reason: 'no_access' })
  })

  it('an answer stored before the mark was recorded is judged by its own citations alone', async () => {
    stubAccess()
    stubChat(givenChat(false))

    expect(answersOf(await readAs(READER_C)).map((m) => m.content)).to.deep.equal([
      'Launches go out on Tuesdays [1].',
      `It also found ${FIRST_SECRET}.`,
      'That is all.',
    ])
  })
})

describe('the rows before a page, in a build whose answers carry no label', () => {
  beforeEach(() => {
    resetVisibility()
    configureHeldSources(undefined, async () => false)
  })
  afterEach(() => {
    sinon.restore()
    resetVisibility()
    configureHeldSources(undefined)
  })

  const stamp = (rows: any[]) =>
    rows.map((row, i) => ({ _id: nextId(), sessionId: SESSION, orgId: ORG, seq: i + 1, createdAt: new Date(Date.UTC(2026, 10, 28, 9, i)), ...row }))

  it('on the oldest page, whose last question is answered on the next, an answer before the hidden one is still shown', async () => {
    stubAccess()
    stubChat(
      stamp([
        question('What does the open handbook say about launches?'),
        answer('Launches go out on Tuesdays [1].', [citation(REC_OPEN, 'Tuesdays')]),
        question('And in the second closed collection?'),
        answer(`It is ${SECOND_SECRET} [1].`, [citation(REC_SECOND, SECOND_SECRET)]),
        question('And the open one again?'),
        answer('Still Tuesdays [1].', [citation(REC_OPEN, 'Tuesdays')]),
        question('Thanks'),
        answer('You are welcome.'),
        question('Bye'),
        answer('Bye.'),
      ]),
    )
    // Rows 1 to 5: no rows before them, and row 6 answers the page's last question.
    const page = await readAs(READER_B, { page: '2', limit: '5' })
    expect(page.map((m: any) => m.messageType)).to.deep.equal(['user_query', 'bot_response', 'user_query', 'bot_response', 'user_query'])
    const [open, closed] = answersOf(page)
    expect(open.answerHidden).to.equal(undefined)
    expect(open.content).to.equal('Launches go out on Tuesdays [1].')
    expect(closed.answerHidden).to.deep.equal({ redacted: true, reason: 'no_access' })
    expect(JSON.stringify(page)).to.not.contain(SECOND_SECRET)
  })

  it("a collaborator's own earlier turn, stored under their sender id, does not leave the owner's later answers unconfirmed for them", async () => {
    stubAccess()
    const live = { citationId: { _id: nextId(), content: 'from the live file', chunkIndex: 1, metadata: { recordId: 'live:jira:ISSUE-1', recordName: 'ISSUE-1', orgId: ORG } } }
    stubChat(
      stamp([
        { messageType: 'user_query', content: 'What does my ticket say?', senderId: READER_C },
        { messageType: 'bot_response', content: 'Your ticket says ship it [1].', citations: [live], senderId: READER_C },
        question('What does the open handbook say about launches?'),
        answer('Launches go out on Tuesdays [1].', [citation(REC_OPEN, 'Tuesdays')]),
      ]),
    )
    // The newest page: the owner's turn; the collaborator's turn is a row before it.
    const [owners] = answersOf(await readAs(READER_C, { page: '1', limit: '2' }))
    expect(owners.answerHidden).to.equal(undefined)
    expect(owners.content).to.equal('Launches go out on Tuesdays [1].')
    // Another reader can't confirm the live read: for them the owner's answer after it stays unconfirmed, as before.
    const [forOthers] = answersOf(await readAs(READER_A, { page: '1', limit: '2' }))
    expect(forOthers.answerHidden).to.deep.equal({ redacted: true, reason: 'access_check_unavailable' })
  })
})

/**
 * Another person's answer that a reader may see, in the same build: its text, and nothing of the asker's run. These are
 * the rows the live test read as each reader, shaped by the per-record view (#6619's cut) and the reader check together.
 */
describe("another person's answer a reader may see, in a build whose answers carry no label", () => {
  beforeEach(() => {
    resetVisibility()
    configureHeldSources(undefined, async () => false)
  })
  afterEach(() => {
    sinon.restore()
    resetVisibility()
    configureHeldSources(undefined)
  })

  const RUN = 'owner-run-0001'
  const EXPIRES = 1_900_000_000_000
  const LINE = 'Waiting for your approval to run create_note on Notes.'
  const card = {
    type: 'tool_call',
    toolCallId: 'call-note',
    toolName: 'mcp_notes_create_note',
    args: JSON.stringify({ title: 'CARD-ARGUMENT' }),
    status: 'awaiting_approval',
    approval: { approvalId: 'ap-1', serverName: 'Notes', toolName: 'create_note', expiresAt: EXPIRES, arguments: { title: 'CARD-ARGUMENT' } },
  }
  const STUB = { type: 'tool_call', toolCallId: 'call-note', stub: true, approval: { approvalId: 'ap-1', serverName: 'Notes', toolName: 'create_note', expiresAt: EXPIRES } }

  const plainAnswer = () => answer('Launches go out on Tuesdays.')
  const chat = (...answers: Array<Record<string, unknown>>): any[] =>
    answers
      .flatMap((a, i) => [question(`Question ${i + 1}`), a])
      .map((row, i) => ({ _id: nextId(), sessionId: SESSION, orgId: ORG, seq: i + 1, createdAt: new Date(Date.UTC(2026, 10, 27, 11, i)), ...row }))

  /** An answer with the steps of its run, as the stream stores it. */
  const stepped = {
    ...plainAnswer(),
    runId: RUN,
    reasoning: [{ content: 'thinking prose' }],
    tools: [{ toolName: 'read', toolResult: { title: 'TOOL-OUTPUT' } }],
    parts: [
      { type: 'text', content: 'Let me look.', runId: RUN },
      { type: 'tool_call', toolCallId: 'c1', toolName: 'knowledgegraph__lookup_record', status: 'completed', resultPreview: 'TOOL-OUTPUT', runId: RUN },
      { type: 'tool_call', toolCallId: 'c2', toolName: 'knowledgegraph__lookup_record', status: 'completed', resultPreview: 'TOOL-OUTPUT', runId: RUN },
      { type: 'text', content: 'Launches go out on Tuesdays.', isFinal: true, runId: RUN },
    ],
    unavailableTools: [{ kind: 'toolset', instanceId: 'inst-1', displayName: 'Tracker', name: 'tracker', problem: 'not_configured', userCanConnect: true, needed: true }],
  }

  it('comes without its steps, says so, and names no run or tool connection of the asker', async () => {
    stubAccess()
    stubChat(chat(stepped))

    const [shown] = answersOf(await readAs(READER_B))
    expect(shown.content).to.equal('Launches go out on Tuesdays.')
    expect(shown.activityWithheld).to.equal(true)
    expect(shown.parts).to.deep.equal([{ type: 'text', content: 'Launches go out on Tuesdays.', isFinal: true }])
    expect(shown.reasoning).to.deep.equal([])
    expect(shown.tools).to.deep.equal([])
    expect(shown).to.not.have.property('unavailableTools')
    const wire = JSON.stringify(shown)
    for (const leaked of ['TOOL-OUTPUT', 'thinking prose', 'inst-1', 'Tracker']) expect(wire).to.not.contain(leaked)
    expect(wire, 'no run of the asker, on the row or in a part').to.not.contain(RUN)
  })

  it("names none of the asker's runs anywhere in the read: rows, ratings, job cards, questions and tool rows", async () => {
    const CHILD = 'owner-child-run-0002'
    const TASK = 'owner-engine-task-0003'
    stubAccess()
    const rows = chat(
      {
        ...plainAnswer(),
        // Its list speaks for the engine's work, whose steps are not on the row.
        sourcesRead: { recordIds: [], complete: true, callsCounted: true },
        runId: RUN,
        feedback: [{ isHelpful: true, runId: RUN }],
        parts: [
          { type: 'sub_agent', runId: CHILD, parentRunId: RUN, roleName: 'researcher', parts: [{ type: 'text', content: 'child notes', runId: CHILD }] },
          { type: 'engine_task', taskId: TASK, runId: RUN },
          { type: 'text', content: 'Launches go out on Tuesdays.', isFinal: true, runId: RUN },
        ],
      },
      // An answer the reader may not see: it cites a record only the owner opens.
      { ...answer('Hidden [1].', [citation(REC_SECOND, 'Hidden')]), runId: RUN, feedback: [{ isHelpful: false, runId: RUN }] },
    )
    // The question a run is still answering names it, and so does a tool row of that run.
    rows[0] = { ...rows[0], runId: RUN }
    rows.push({ _id: nextId(), sessionId: SESSION, orgId: ORG, seq: rows.length + 1, createdAt: new Date(Date.UTC(2026, 10, 27, 12)), messageType: 'tool_call', content: '', requestedBy: OWNER, runId: RUN, tools: [] })
    stubChat(rows)

    const messages = await readAs(READER_B)
    const [shown, hidden] = answersOf(messages)
    expect(shown.parts.filter((p: { type: string }) => p.type === 'sub_agent')).to.deep.equal([{ type: 'sub_agent', roleName: 'researcher', parts: [] }])
    expect(hidden.answerHidden).to.not.equal(undefined)
    const wire = JSON.stringify(messages)
    for (const run of [RUN, CHILD, TASK]) expect(wire, run).to.not.contain(run)
    // Their asker still follows their own runs.
    expect(JSON.stringify(await readAs(OWNER))).to.contain(RUN).and.to.contain(CHILD)
  })

  it('its asker gets it as stored', async () => {
    stubAccess()
    stubChat(chat(stepped))

    const [own] = answersOf(await readAs(OWNER))
    expect(own).to.not.have.property('activityWithheld')
    expect(own.parts).to.have.length(4)
    expect(own.unavailableTools).to.have.length(1)
  })

  it('an answer with nothing left out does not say anything was', async () => {
    stubAccess()
    stubChat(chat({ ...plainAnswer(), parts: [{ type: 'text', content: 'Launches go out on Tuesdays.', isFinal: true }] }))

    const [shown] = answersOf(await readAs(READER_B))
    expect(shown).to.not.have.property('activityWithheld')
  })

  it("a run stopped on its asker's approval card reads as one line on how the card stands, never the asker's waiting line", async () => {
    stubAccess()
    const waiting = {
      ...answer(`I will write it down.\n\n${LINE}`),
      parts: [{ type: 'text', content: 'Let me write it.' }, card, { type: 'text', content: `I will write it down.\n\n${LINE}`, isFinal: true }],
    }
    stubChat(chat(waiting))

    const [shown] = answersOf(await readAs(READER_B))
    expect(shown.content).to.equal('I will write it down.')
    expect(shown.parts).to.deep.equal([{ ...STUB, status: 'awaiting_approval' }, { type: 'text', content: 'I will write it down.', isFinal: true }])
    expect(JSON.stringify(shown)).to.not.contain('CARD-ARGUMENT').and.not.contain('Waiting for your approval')
  })

  it('once its asker allowed the call, the line says so', async () => {
    stubAccess()
    const answered = {
      ...answer(LINE),
      parts: [card, { type: 'text', content: LINE, isFinal: true }],
      approvalAnswered: { decision: 'approved', ran: true, at: new Date(EXPIRES - 60_000) },
    }
    stubChat(chat(answered))

    const [shown] = answersOf(await readAs(READER_B))
    expect(shown.content).to.equal('')
    expect(shown.parts).to.deep.equal([{ ...STUB, status: 'approved' }])
  })
})

/**
 * The live case once a later run in a chat others read is given the earlier answers only: the owner's first answer
 * cites the open record although its search also returned a closed one. The second, given her answers and none of
 * that search, has nothing of the closed record to state. The third searches again, finds the closed record and cites
 * it; the fourth cites the open record again.
 */
const answersOnlyChat = (): any[] =>
  [
    question('What does our handbook say?'),
    answer('Launches go out on Tuesdays [1].', [citation(REC_OPEN, 'Tuesdays')]),
    question('What did the other result say?'),
    answer('I would have to search again to say.'),
    question('Search again, then.'),
    answer(`The code word is ${FIRST_SECRET} [1].`, [citation(REC_FIRST, FIRST_SECRET)]),
    question('And the open handbook?'),
    answer('Launches go out on Tuesdays [1].', [citation(REC_OPEN, 'Tuesdays')]),
  ].map((row, i) => ({ _id: nextId(), sessionId: SESSION, orgId: ORG, seq: i + 1, createdAt: new Date(Date.UTC(2026, 10, 27, 11, i)), ...row }))

describe('a chat others read, its later answers given the earlier answers only', () => {
  beforeEach(() => {
    resetVisibility()
    configureHeldSources(undefined, async () => false)
  })
  afterEach(() => {
    sinon.restore()
    resetVisibility()
    configureHeldSources(undefined)
  })

  it('a reader sees each answer that states nothing hidden, and loses one only once it cites what they cannot open', async () => {
    stubAccess()
    stubChat(answersOnlyChat())

    const messages = await readAs(READER_B)
    expect(answersOf(messages).map((m: any) => m.answerHidden)).to.deep.equal([
      undefined,
      undefined,
      { redacted: true, reason: 'no_access' },
      // After an answer hidden from them, as the no-label rule has it.
      { redacted: true, reason: 'no_access' },
    ])
    expect(JSON.stringify(messages)).to.not.contain(FIRST_SECRET)
    // A reader who can open the record the third answer cites reads all four.
    expect(answersOf(await readAs(READER_A)).map((m: any) => m.answerHidden)).to.deep.equal([undefined, undefined, undefined, undefined])
  })
})
