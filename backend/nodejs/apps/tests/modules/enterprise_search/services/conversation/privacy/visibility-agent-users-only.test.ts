import { expect } from 'chai'
import sinon from 'sinon'
import { getConversationRepository } from '../../../../../../src/libs/repositories/conversation'
import {
  absentRow,
  agentUsersOnlyOf,
  configureVisibility,
  everyMemberOf,
  includableRows,
  isAbsent,
  readerView,
  resetVisibility,
  visibleRows,
  visibleToEach,
  withoutAbsent,
  type Reader,
  type ReaderRow,
  type ReaderSession,
  type VisibilityDeps,
} from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { VerdictStore } from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/verdict-store'
import { labelContentHash } from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/label'
import { stampTurnRow } from '../../../../../../src/modules/enterprise_search/services/conversation/turn/turn-run'

/**
 * A row kept to the users of some agents (`agentUsersOnly`): a turn built on an agent's own work. Whoever can't use one of
 * those agents is given nothing of it, not even that it is there; its asker, and anyone who can use them, read it as any
 * other row.
 */

const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const ROOM = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const ASKER = 'd00000000000000000000001'
const USER = 'c00000000000000000000002'
const OTHER = 'b00000000000000000000003'
const AGENT = 'helper-agent'

const T0 = new Date('2026-10-01T10:00:00Z')
const T1 = new Date('2026-10-02T10:00:00Z')

const session: ReaderSession = {
  _id: ROOM,
  orgId: ORG,
  userId: ASKER,
  sharedWith: [
    { userId: USER, accessLevel: 'write', addedAt: T0 },
    { userId: OTHER, accessLevel: 'write', addedAt: T0 },
  ],
}

let n = 0
/** The rows of the world a test made last. */
let stored: Row[] = []
const nextId = (): string => (++n).toString(16).padStart(24, '0')

const label = (ver: string, hash: string, over: Record<string, unknown> = {}): Record<string, unknown> => ({
  v: 5,
  ver,
  contentHash: hash,
  direct: { records: [], vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] },
  parents: [],
  complete: true,
  tagset: 1,
  pub: true,
  ...over,
})

type Row = ReaderRow & Record<string, unknown>

const question = (content: string, over: Record<string, unknown> = {}): Row => ({
  _id: nextId(),
  sessionId: ROOM,
  orgId: ORG,
  messageType: 'user_query',
  authorUserId: ASKER,
  seq: ++n,
  content,
  createdAt: T1,
  ...over,
})

const answer = (content: string, over: Record<string, unknown> = {}, labelOver: Record<string, unknown> = {}): Row => {
  const labelVer = nextId()
  const parts = [{ type: 'text', content }]
  return {
    _id: nextId(),
    sessionId: ROOM,
    orgId: ORG,
    messageType: 'bot_response',
    requestedBy: ASKER,
    seq: ++n,
    content,
    parts,
    labelVer,
    provenance: label(labelVer, labelContentHash(content, parts), labelOver),
    createdAt: T1,
    ...over,
  }
}

interface World {
  deps: Partial<VisibilityDeps>
  agentAsks: Array<{ userId: string; key: string }>
}

/** Who may use the agent: `USER`, and the asker unless `askerLost`. */
const world = (rows: Row[], opts: { askerLost?: boolean; unknown?: boolean } = {}): World => {
  stored = rows
  const store = new Map(rows.map((r) => [String(r._id), r]))
  const agentAsks: World['agentAsks'] = []
  return {
    agentAsks,
    deps: {
      readable: async (_who, ids) => ({
        readable: new Set(ids),
        asked: new Set(ids),
        deleted: new Set(),
        failed: false,
        validUntil: Date.now() + 30_000,
      }),
      labels: async (_org, ids) => new Map(ids.flatMap((id) => (store.has(id) ? [[id, store.get(id) as ReaderRow]] : []))),
      audiences: async (_org, ids) => new Map(ids.map((id) => [id, 0])),
      runs: async () => [],
      canUseAgent: async (who, key) => {
        agentAsks.push({ userId: who.userId, key })
        if (opts.unknown) return undefined
        if (key !== AGENT) return false
        return who.userId === USER || (who.userId === ASKER && !opts.askerLost)
      },
      canReadConversation: async () => undefined,
      canReadProject: async () => undefined,
      sharedText: (text) => text,
      switchAt: async () => T0.getTime(),
      labelRule: async () => true,
      store: new VerdictStore(),
    },
  }
}

const reader = (userId: string): Reader => ({ userId, orgId: ORG, member: true })

/** A question to the room's assistant quoting the agent's answer, its answer and a card. */
const hiddenTurn = () => {
  const q = question('What does the quoted text say?', {
    agentUsersOnly: [AGENT],
    mentions: [{ type: 'user', id: OTHER }],
  })
  const a = answer('It says hello.', { inReplyTo: q._id, agentUsersOnly: [AGENT] })
  const card = { _id: nextId(), sessionId: ROOM, messageType: 'tool_call', requestedBy: ASKER, inReplyTo: q._id, content: '', createdAt: T1 }
  return { q, a, card }
}

describe('a turn kept to the users of an agent (agentUsersOnly)', () => {
  // As a store gives them: no answer here keeps what a label names beside its lists.
  beforeEach(() => {
    sinon.stub(getConversationRepository(), 'listLabelledAnswers').callsFake(async () =>
      stored.flatMap(({ messageType, seq, labelVer }) => (messageType === 'bot_response' || messageType === 'error' ? [{ seq: seq as number, labelVer: labelVer as string }] : [])))
  })
  afterEach(() => {
    sinon.restore()
    resetVisibility()
  })

  describe('the mark', () => {
    it('reads a list of agent keys, unique and sorted, and nothing else', () => {
      expect(agentUsersOnlyOf({ agentUsersOnly: ['b', 'a', 'b', '', 3] })).to.deep.equal(['a', 'b'])
      expect(agentUsersOnlyOf({})).to.deep.equal([])
      expect(agentUsersOnlyOf({ agentUsersOnly: 'a' })).to.deep.equal([])
    })

    it("is stamped on every row a turn's run writes, and left off when the run has none", () => {
      const stamped = stampTurnRow({ messageType: 'tool_call', content: '' }, { agentUsersOnly: [AGENT] })
      expect(stamped.agentUsersOnly).to.deep.equal([AGENT])
      expect(stampTurnRow({ messageType: 'tool_call', content: '' }, {})).to.not.have.property('agentUsersOnly')
      expect(stampTurnRow({ messageType: 'tool_call', content: '' }, { agentUsersOnly: [] })).to.not.have.property(
        'agentUsersOnly',
      )
    })
  })

  describe('the verdict', () => {
    it("someone who can't use the agent is given none of the turn: not the question, the answer or the card", async () => {
      const { q, a, card } = hiddenTurn()
      const w = world([q, a, card as Row])
      const verdicts = await visibleRows(reader(OTHER), session, [q, a, card], { deps: w.deps, member: true })
      for (const row of [q, a, card]) {
        expect(verdicts.get(String(row._id)), String(row.messageType)).to.include({
          verdict: 'hidden',
          reason: 'agent',
          absent: true,
        })
      }
    })

    it('someone who can use the agent, and the asker, read it as any other turn', async () => {
      const { q, a, card } = hiddenTurn()
      const w = world([q, a, card as Row])
      for (const who of [USER, ASKER]) {
        const verdicts = await visibleRows(reader(who), session, [q, a, card], { deps: w.deps, member: true })
        for (const row of [q, a, card]) {
          expect(verdicts.get(String(row._id))?.absent, `${who} ${String(row.messageType)}`).to.equal(undefined)
          expect(verdicts.get(String(row._id))?.verdict).to.equal('visible')
        }
      }
    })

    it('the asker keeps their own turn after they lose the agent: it is theirs', async () => {
      const { q } = hiddenTurn()
      const w = world([q], { askerLost: true })
      const verdicts = await visibleRows(reader(ASKER), session, [q], { deps: w.deps, member: true })
      expect(verdicts.get(String(q._id))).to.include({ verdict: 'visible' })
      expect(w.agentAsks).to.deep.equal([])
    })

    it('a check that cannot say whether they may use the agent gives them nothing', async () => {
      const { q, a } = hiddenTurn()
      const w = world([q, a], { unknown: true })
      const verdicts = await visibleRows(reader(USER), session, [q, a], { deps: w.deps, member: true })
      expect(verdicts.get(String(q._id))?.absent).to.equal(true)
      expect(verdicts.get(String(a._id))?.absent).to.equal(true)
      w.deps.canUseAgent = async () => {
        throw new Error('down')
      }
      const again = await visibleRows(reader(USER), session, [q], { deps: w.deps, member: true })
      expect(again.get(String(q._id))?.absent).to.equal(true)
    })

    it('an agent the caller already knows the reader may use is not asked about', async () => {
      const { q } = hiddenTurn()
      const w = world([q], { unknown: true })
      const verdicts = await visibleRows(reader(OTHER), session, [q], {
        deps: w.deps,
        member: true,
        usableAgents: [AGENT],
      })
      expect(verdicts.get(String(q._id))?.verdict).to.equal('visible')
      expect(w.agentAsks).to.deep.equal([])
    })

    it('the agent is asked once per read, however many rows name it', async () => {
      const { q, a, card } = hiddenTurn()
      const w = world([q, a, card as Row])
      await visibleRows(reader(OTHER), session, [q, a, card], { deps: w.deps, member: true })
      expect(w.agentAsks).to.deep.equal([{ userId: OTHER, key: AGENT }])
    })

    it('every agent of the mark must be usable', async () => {
      const q = question('Both.', { agentUsersOnly: [AGENT, 'other-agent'] })
      const w = world([q])
      const verdicts = await visibleRows(reader(USER), session, [q], { deps: w.deps, member: true })
      expect(verdicts.get(String(q._id))?.absent).to.equal(true)
    })

    it('the answer is kept by its stored mark, even when the row handed in has lost it', async () => {
      const { a } = hiddenTurn()
      const w = world([a])
      const reshaped: Row = { ...a }
      delete reshaped.agentUsersOnly
      const verdicts = await visibleRows(reader(OTHER), session, [reshaped], { deps: w.deps, member: true })
      expect(verdicts.get(String(a._id))?.absent).to.equal(true)
    })

    it('a row of the turn without a mark of its own goes with its absent question', async () => {
      const { q } = hiddenTurn()
      const plainAnswer = answer('No mark of its own.', { inReplyTo: q._id })
      const w = world([q, plainAnswer])
      const verdicts = await visibleRows(reader(OTHER), session, [q, plainAnswer], { deps: w.deps, member: true })
      expect(verdicts.get(String(plainAnswer._id))?.absent).to.equal(true)
    })

    it('the reader that stands for every member is given none of it', async () => {
      const { q } = hiddenTurn()
      const w = world([q])
      const verdicts = await visibleRows(everyMemberOf(ORG), session, [q], { deps: w.deps, member: true })
      expect(verdicts.get(String(q._id))?.absent).to.equal(true)
    })

    it('a row with no mark is judged as before', async () => {
      const q = question('Plain.')
      const a = answer('Plain answer.', { inReplyTo: q._id })
      const w = world([q, a])
      const verdicts = await visibleRows(reader(OTHER), session, [q, a], { deps: w.deps, member: true })
      expect(verdicts.get(String(q._id))?.verdict).to.equal('visible')
      expect(verdicts.get(String(a._id))?.verdict).to.equal('visible')
      expect(w.agentAsks).to.deep.equal([])
    })

    it('a notice tells only the people who may read the row: the agent user, never the person it names', async () => {
      const { q } = hiddenTurn()
      const w = world([q])
      configureVisibility(w.deps)
      const verdicts = await visibleToEach([reader(USER), reader(OTHER)], session, q, { member: true, labelsLoaded: true })
      expect(verdicts[0]?.verdict).to.equal('visible')
      expect(verdicts[1]).to.include({ verdict: 'hidden', absent: true })
    })
  })

  describe('what a read gives', () => {
    it("readerView hands an absent row on as a bare stub, which the list leaves out; the agent user's rows are as before", async () => {
      const before = question('Before.')
      const { q, a, card } = hiddenTurn()
      const w = world([before, q, a, card as Row])
      const { rows } = await readerView(reader(OTHER), session, [before, q, a, card], { deps: w.deps, member: true })
      expect(rows[1]).to.deep.equal(absentRow(q))
      expect(rows[1]).to.deep.equal({ _id: q._id, messageType: 'user_query', absent: true })
      expect(rows.slice(1).every(isAbsent)).to.equal(true)
      expect(withoutAbsent(rows).map((r) => (r as Row)._id)).to.deep.equal([before._id])
      expect(JSON.stringify(rows)).to.not.include('quoted text')
      expect(JSON.stringify(rows)).to.not.include('hello')

      const forUser = await readerView(reader(USER), session, [before, q, a, card], { deps: w.deps, member: true })
      expect(forUser.rows.some(isAbsent)).to.equal(false)
      expect((forUser.rows[1] as Row).content).to.equal('What does the quoted text say?')
      expect((forUser.rows[2] as Row).content).to.equal('It says hello.')
    })

    it('a row read with no id that is kept to an agent is absent, unless it is the reader’s own', async () => {
      const { q } = hiddenTurn()
      const idless: Row = { ...q }
      delete idless._id
      const w = world([])
      const forOther = await readerView(reader(OTHER), session, [idless], { deps: w.deps, member: true })
      expect(isAbsent(forOther.rows[0] as object)).to.equal(true)
      const forAsker = await readerView(reader(ASKER), session, [idless], { deps: w.deps, member: true })
      expect(isAbsent(forAsker.rows[0] as object)).to.equal(false)
    })

    it("nothing of the turn reaches a non-user's model, not even an empty row; the agent user's model gets it", async () => {
      const before = question('Before.')
      const { q, a } = hiddenTurn()
      const w = world([before, q, a])
      const forOther = await includableRows(reader(OTHER), session, [before, q, a], { deps: w.deps })
      expect(forOther.map((r) => (r as Row)._id)).to.deep.equal([before._id])
      const forUser = await includableRows(reader(USER), session, [before, q, a], { deps: w.deps })
      expect(forUser.map((r) => (r as Row)._id)).to.deep.equal([before._id, q._id, a._id])
    })

    it("a note replying to the hidden turn shows as a reply to nothing: no quote, no placeholder, no id; the agent user reads the quote", async () => {
      const { q, a } = hiddenTurn()
      const toQuestion = {
        ...question('Agreed.', { authorUserId: USER, messageType: 'note' }),
        replyTo: { messageId: q._id, authorUserId: ASKER, kind: 'message', excerpt: 'What does the quoted text say?' },
      }
      const toAnswer = {
        ...question('Nice.', { authorUserId: USER, messageType: 'note' }),
        replyTo: { messageId: a._id, authorUserId: ASKER, kind: 'answer', agentKey: AGENT, excerpt: 'It says hello.', ver: a.labelVer },
      }
      const w = world([q, a, toQuestion, toAnswer])
      // The hidden turn is not on the page: the quotes are judged on their own.
      const { rows } = await readerView(reader(OTHER), session, [toQuestion, toAnswer], { deps: w.deps, member: true })
      expect((rows[0] as Row).content).to.equal('Agreed.')
      expect((rows[1] as Row).content).to.equal('Nice.')
      // "You can't see the quoted answer" would say there is an answer: the reply quotes nothing at all.
      for (const row of rows) expect(row as Row).to.not.have.property('replyTo')
      const sent = JSON.stringify(rows)
      expect(sent).to.not.include('hello')
      expect(sent).to.not.include('quoted text')
      expect(sent).to.not.include(String(q._id))
      expect(sent).to.not.include(String(a._id))
      expect(sent).to.not.include(AGENT)
      expect(sent).to.not.include('withheld')

      // On the page with the turn, the same.
      const page = await readerView(reader(OTHER), session, [q, a, toQuestion, toAnswer], { deps: w.deps, member: true })
      expect(withoutAbsent(page.rows).map((r) => (r as Row)._id)).to.deep.equal([toQuestion._id, toAnswer._id])
      expect(page.rows[2] as Row).to.not.have.property('replyTo')
      expect(page.rows[3] as Row).to.not.have.property('replyTo')

      const forUser = await readerView(reader(USER), session, [toQuestion], { deps: w.deps, member: true })
      expect((forUser.rows[0] as Row).replyTo).to.deep.include({ excerpt: 'What does the quoted text say?' })
    })

    it('a reply that stored no words of the hidden answer is no reply to anything either, so it names neither the answer nor its agent', async () => {
      const { a } = hiddenTurn()
      const wordless = {
        ...question('Thanks.', { authorUserId: USER, messageType: 'note' }),
        replyTo: { messageId: a._id, authorUserId: ASKER, kind: 'answer', agentKey: AGENT, excerpt: '', ver: a.labelVer },
      }
      const w = world([a, wordless])
      const { rows } = await readerView(reader(OTHER), session, [wordless], { deps: w.deps, member: true })
      expect(rows[0] as Row).to.include({ content: 'Thanks.' })
      expect(rows[0] as Row).to.not.have.property('replyTo')
      expect(JSON.stringify(rows)).to.not.include(AGENT)
      // Whoever may use the agent still sees what it replies to.
      const forUser = await readerView(reader(USER), session, [wordless], { deps: w.deps, member: true })
      expect((forUser.rows[0] as Row).replyTo).to.deep.include({ messageId: a._id, kind: 'answer' })
    })

    it('with the label rule off, a reply to the hidden turn still quotes nothing for who may not use the agent', async () => {
      const { a } = hiddenTurn()
      const toAnswer = {
        ...question('Nice.', { authorUserId: USER, messageType: 'note' }),
        replyTo: { messageId: a._id, authorUserId: ASKER, kind: 'answer', agentKey: AGENT, excerpt: 'It says hello.', ver: a.labelVer },
      }
      const w = world([a, toAnswer])
      w.deps.labelRule = async () => false
      const view = { deps: w.deps, member: true, perRecordView: async <R extends object>(list: R[]) => list }
      const { rows } = await readerView(reader(OTHER), session, [toAnswer], view)
      expect(rows[0] as Row).to.include({ content: 'Nice.' })
      expect(rows[0] as Row).to.not.have.property('replyTo')
      const sent = JSON.stringify(rows)
      expect(sent).to.not.include('hello')
      expect(sent).to.not.include(String(a._id))
      expect(sent).to.not.include(AGENT)
      const forUser = await readerView(reader(USER), session, [toAnswer], view)
      expect((forUser.rows[0] as Row).replyTo).to.deep.include({ messageId: a._id, kind: 'answer' })
    })

    it('with the label rule off, an agent-only answer also given earlier results stays absent, so a reply to it quotes nothing', async () => {
      const { q, a } = hiddenTurn()
      const given = { ...a, earlierResults: true }
      const toAnswer = {
        ...question('Nice.', { authorUserId: USER, messageType: 'note' }),
        replyTo: { messageId: given._id, authorUserId: ASKER, kind: 'answer', agentKey: AGENT, excerpt: 'It says hello.', ver: given.labelVer },
      }
      const w = world([q, given, toAnswer])
      w.deps.labelRule = async () => false
      const view = { deps: w.deps, member: true, perRecordView: async <R extends object>(list: R[]) => list }
      const { rows } = await readerView(reader(OTHER), session, [q, given, toAnswer], view)
      expect(rows[2] as Row).to.include({ content: 'Nice.' })
      expect(rows[2] as Row).to.not.have.property('replyTo')
      expect(JSON.stringify(rows[2])).to.not.include('hello')
    })

    it('a question quoting an answer of a row the reader may not have at all is a reply to nothing, not a withheld quote', async () => {
      const { q } = hiddenTurn()
      const quoting = {
        ...question('Why?', { authorUserId: USER }),
        replyTo: { messageId: q._id, authorUserId: ASKER, kind: 'message', excerpt: 'Quoted excerpt:\n"""\nIt says hello.\n"""' },
      }
      const w = world([q, quoting])
      const { rows } = await readerView(reader(OTHER), session, [quoting], { deps: w.deps, member: true })
      expect(rows[0] as Row).to.not.have.property('replyTo')
      expect(JSON.stringify(rows)).to.not.include(String(q._id))
      expect(JSON.stringify(rows)).to.not.include('withheld')
    })

    it('an agent the read was granted keeps the reply to its thread\'s answer, even when asking about the agent fails', async () => {
      // An answer of the agent's own thread (another session), replied to in the room.
      const a = answer('It says hello.', { sessionId: nextId() })
      const toAnswer = {
        ...question('Nice.', { authorUserId: USER, messageType: 'note' }),
        replyTo: { messageId: a._id, authorUserId: ASKER, kind: 'answer', agentKey: AGENT, excerpt: 'It says hello.', ver: a.labelVer },
      }
      const w = world([a, toAnswer])
      w.deps.canUseAgent = async () => {
        throw new Error('agent service down')
      }
      const { rows } = await readerView(reader(USER), session, [toAnswer], { deps: w.deps, member: true, usableAgents: [AGENT] })
      expect((rows[0] as Row).replyTo).to.deep.include({ messageId: a._id, kind: 'answer' })
    })

    it('a reply to an answer hidden for its sources (not kept to an agent) keeps "You can\'t see the quoted answer"', async () => {
      const record = { records: ['r-board-deck'], vrids: ['v-board-deck'], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] }
      const hidden = answer('Four runbooks.', {}, { direct: record })
      const reply = {
        ...question('Noted.', { authorUserId: USER, messageType: 'note' }),
        replyTo: { messageId: hidden._id, authorUserId: ASKER, kind: 'answer', excerpt: 'Four runbooks.', ver: hidden.labelVer },
      }
      const w = world([hidden, reply])
      w.deps.readable = async (_who, ids) => ({
        readable: new Set<string>(),
        asked: new Set(ids),
        deleted: new Set(),
        failed: false,
        validUntil: Date.now() + 30_000,
      })
      const { rows } = await readerView(reader(OTHER), session, [reply], { deps: w.deps, member: true })
      expect((rows[0] as Row).replyTo).to.deep.include({ messageId: hidden._id, excerpt: '', withheld: true })
      expect(JSON.stringify(rows)).to.not.include('Four runbooks')
    })

    it("a person's quote of another person's question is kept when that question is no one's to hide", async () => {
      const plain = question('Plain words.')
      const reply = {
        ...question('Yes.', { authorUserId: USER, messageType: 'note' }),
        replyTo: { messageId: plain._id, authorUserId: ASKER, kind: 'message', excerpt: 'Plain words.' },
      }
      const w = world([plain, reply])
      const { rows } = await readerView(reader(OTHER), session, [reply], { deps: w.deps, member: true })
      expect((rows[0] as Row).replyTo).to.deep.include({ excerpt: 'Plain words.' })
    })
  })

  describe('the history a later turn is given (`keptTo`: what that turn is kept to)', () => {
    const idsOf = (rows: object[]) => rows.map((r) => (r as Row)._id)

    it("a turn kept to nobody is given none of a kept turn, not even the asker's own, nor the rest of its turn", async () => {
      const before = question('Before.')
      const { q, a, card } = hiddenTurn()
      const later = question('Anything new on the Q4 plan?')
      const rows = [before, q, a, card, later]
      const w = world(rows)
      // Without it, as before: the asker's own turn goes to the asker's model.
      expect(idsOf(await includableRows(reader(ASKER), session, rows, { deps: w.deps }))).to.deep.equal(idsOf(rows))
      expect(idsOf(await includableRows(reader(ASKER), session, rows, { deps: w.deps, keptTo: [] }))).to.deep.equal([before._id, later._id])
      expect(idsOf(await includableRows(reader(USER), session, rows, { deps: w.deps, keptTo: [] }))).to.deep.equal([before._id, later._id])
    })

    it("a turn kept to the agent is given the rows kept to it, as an agent's own thread, where every row is, gives them all", async () => {
      const { q, a, card } = hiddenTurn()
      const next = question('And in French?', { agentUsersOnly: [AGENT] })
      const rows = [q, a, { ...card, agentUsersOnly: [AGENT] }, next]
      const w = world(rows)
      expect(idsOf(await includableRows(reader(ASKER), session, rows, { deps: w.deps, keptTo: [AGENT] }))).to.deep.equal(idsOf(rows))
      expect(idsOf(await includableRows(reader(USER), session, rows, { deps: w.deps, keptTo: [AGENT] }))).to.deep.equal(idsOf(rows))
    })

    it('a row kept to an agent beyond those of the turn is left out, even when it shares one with it', async () => {
      const both = question('Built on both.', { agentUsersOnly: [AGENT, 'other-agent'] })
      const plain = question('Plain.')
      const w = world([both, plain])
      expect(idsOf(await includableRows(reader(ASKER), session, [both, plain], { deps: w.deps, keptTo: [AGENT] }))).to.deep.equal([plain._id])
      expect(idsOf(await includableRows(reader(ASKER), session, [both, plain], { deps: w.deps, keptTo: [AGENT, 'other-agent'] }))).to.deep.equal([
        both._id,
        plain._id,
      ])
    })

    it("an answer is judged by its stored mark, even when the row handed in has lost it", async () => {
      const { q, a } = hiddenTurn()
      const handedIn = { ...a }
      delete handedIn.agentUsersOnly
      const w = world([q, a])
      const given = await includableRows(reader(ASKER), session, [handedIn], { deps: w.deps, keptTo: [] })
      expect(given).to.deep.equal([])
    })

    it('a row read with no id goes only when the turn is kept to every agent of its mark', async () => {
      const { q } = hiddenTurn()
      const idless: Row = { ...q }
      delete idless._id
      const w = world([])
      expect(await includableRows(reader(ASKER), session, [idless], { deps: w.deps, keptTo: [] })).to.have.length(0)
      expect(await includableRows(reader(ASKER), session, [idless], { deps: w.deps, keptTo: [AGENT] })).to.have.length(1)
    })
  })

  describe("its asker's share of the answer", () => {
    /** The turn, its answer shared with everyone by its asker; `consent` adds to the share. */
    const sharedTurn = (consent: Record<string, unknown> = {}) => {
      const t = hiddenTurn()
      t.a.consent = { ver: t.a.labelVer, scope: 'everyone', by: ASKER, at: T1, ...consent }
      return t
    }
    const verdictsOf = async (who: string, rows: Row[], w: World) =>
      visibleRows(reader(who), session, rows, { deps: w.deps, member: true })

    it("a share with everyone gives someone who can't use the agent the answer's text; its question stays absent", async () => {
      const { q, a } = sharedTurn()
      const w = world([q, a])
      const verdicts = await verdictsOf(OTHER, [q, a], w)
      expect(verdicts.get(String(a._id))).to.include({ verdict: 'visible' })
      expect(verdicts.get(String(q._id))?.absent).to.equal(true)
    })

    it("a share kept to the agent's users gives someone who can't use the agent nothing: no text, no placeholder, no count", async () => {
      const { q, a, card } = sharedTurn({ agents: [AGENT] })
      const w = world([q, a, card as Row])
      const verdicts = await verdictsOf(OTHER, [q, a, card as Row], w)
      for (const row of [q, a, card]) {
        expect(verdicts.get(String(row._id)), String(row.messageType)).to.include({ verdict: 'hidden', reason: 'agent', absent: true })
      }
      const { rows } = await readerView(reader(OTHER), session, [q, a, card], { deps: w.deps, member: true })
      expect(withoutAbsent(rows)).to.deep.equal([])
      expect(JSON.stringify(rows)).to.not.include('hello')
      expect(await includableRows(reader(OTHER), session, [q, a], { deps: w.deps })).to.deep.equal([])
    })

    it("a share kept to the agent's users gives someone who can use the agent the answer", async () => {
      const { q, a } = sharedTurn({ agents: [AGENT] })
      const w = world([q, a])
      const verdicts = await verdictsOf(USER, [q, a], w)
      expect(verdicts.get(String(a._id))).to.include({ verdict: 'visible' })
      expect(verdicts.get(String(a._id))?.absent).to.equal(undefined)
      const { rows } = await readerView(reader(USER), session, [a], { deps: w.deps, member: true })
      expect((rows[0] as Row).content).to.equal('It says hello.')
    })

    it("a share kept to an agent beyond the turn's covers only who can use that one too", async () => {
      const { q, a } = sharedTurn({ agents: [AGENT, 'other-agent'] })
      const w = world([q, a])
      // USER can use AGENT but not the other: the share does not cover them, and the answer is the turn's again.
      const verdicts = await verdictsOf(USER, [q, a], w)
      expect(verdicts.get(String(a._id))?.absent).to.equal(undefined)
      const forOther = await verdictsOf(OTHER, [q, a], w)
      expect(forOther.get(String(a._id))?.absent).to.equal(true)
    })

    it('a share that counts on an earlier share covers only who that one holds for', async () => {
      // The earlier answer used the agent: whoever can't use it doesn't read it whole, and nobody shared it with them.
      const direct = { records: [], vrids: [], nodes: [], saVrids: [], personal: [], agents: [{ key: AGENT, kind: 'service' }], chat: [], projects: [], marks: [] }
      const earlier = answer('Earlier.', { requestedBy: USER }, { direct })
      const { q, a } = sharedTurn({ on: [{ row: earlier._id, ver: earlier.labelVer }] })
      const w = world([earlier, q, a])
      const forOther = await verdictsOf(OTHER, [q, a], w)
      expect(forOther.get(String(a._id))).to.include({ verdict: 'hidden', absent: true })
      const forUser = await verdictsOf(USER, [q, a], w)
      expect(forUser.get(String(a._id))).to.include({ verdict: 'visible' })
    })

    it("with the label rule off, a share kept to the agent's users still gives someone who can't use it nothing", async () => {
      const { q, a } = sharedTurn({ agents: [AGENT] })
      const w = world([q, a])
      w.deps.labelRule = async () => false
      const view = { deps: w.deps, member: true, perRecordView: async <R extends object>(list: R[]) => list }
      const forOther = await visibleRows(reader(OTHER), session, [q, a], view)
      expect(forOther.get(String(a._id))?.absent).to.equal(true)
      const plain = sharedTurn()
      const w2 = world([plain.q, plain.a])
      w2.deps.labelRule = async () => false
      const forOtherPlain = await visibleRows(reader(OTHER), session, [plain.q, plain.a], { ...view, deps: w2.deps })
      expect(forOtherPlain.get(String(plain.a._id))?.absent).to.equal(undefined)
      // Nor one that counts on an earlier share, which this read can't hold for them.
      const counting = sharedTurn({ on: [{ row: plain.a._id, ver: plain.a.labelVer }] })
      const w3 = world([counting.q, counting.a])
      w3.deps.labelRule = async () => false
      const forOtherCounting = await visibleRows(reader(OTHER), session, [counting.q, counting.a], { ...view, deps: w3.deps })
      expect(forOtherCounting.get(String(counting.a._id))?.absent).to.equal(true)
    })
  })
})
