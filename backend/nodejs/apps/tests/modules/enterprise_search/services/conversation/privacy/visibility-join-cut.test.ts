import { expect } from 'chai'
import {
  configureVisibility,
  everyMemberOf,
  memberSinceOf,
  readerView,
  rememberAnswerClosures,
  resetVisibility,
  visibleRows,
  type JoinCut,
  type Reader,
  type ReaderRow,
  type ReaderSession,
  type VisibilityDeps,
} from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { VerdictStore } from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/verdict-store'
import { labelContentHash } from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/label'
import { memoryClosureStore } from './closure-world'

/**
 * Someone added to a chat "from now on" reads it from the time they were added (the join cut). An answer written after
 * that, built on an answer, question or file from before it, carries words from before it: it is there for them (its
 * question is theirs), but hidden as built on something they can't see, unless it was shared with them. However its
 * label is read: the walk of its parents, or the closure that folded them away.
 */

const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const ROOM = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const ALICE = 'a00000000000000000000001'
const BOB = 'b00000000000000000000002'

const T0 = new Date('2026-10-01T10:00:00Z')
const JOIN = new Date('2026-10-02T10:00:00Z')
const T2 = new Date('2026-10-03T10:00:00Z')

const session: ReaderSession = {
  _id: ROOM,
  orgId: ORG,
  userId: ALICE,
  sharedWith: [{ userId: BOB, accessLevel: 'write', addedAt: JOIN, readsFrom: JOIN }],
}

let n = 0
const nextId = (): string => (++n).toString(16).padStart(24, '0')

type Row = ReaderRow & Record<string, unknown>

const question = (content: string, at: Date, over: Record<string, unknown> = {}): Row => ({
  _id: nextId(),
  sessionId: ROOM,
  orgId: ORG,
  messageType: 'user_query',
  authorUserId: ALICE,
  content,
  createdAt: at,
  ...over,
})

const answer = (q: Row, content: string, at: Date, parents: Row[] = [], over: Record<string, unknown> = {}): Row => {
  const labelVer = nextId()
  const parts = [{ type: 'text', content }]
  return {
    _id: nextId(),
    sessionId: ROOM,
    orgId: ORG,
    messageType: 'bot_response',
    requestedBy: ALICE,
    inReplyTo: q._id,
    content,
    parts,
    labelVer,
    provenance: {
      v: 5,
      ver: labelVer,
      contentHash: labelContentHash(content, parts),
      direct: { records: [], vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] },
      parents: parents.map((p) => ({ id: String(p._id), ver: (p.labelVer as string | undefined) ?? '', mode: 'text' })),
      complete: true,
      tagset: 1,
      pub: true,
    },
    createdAt: at,
    ...over,
  }
}

const sharedWithBob = (row: Row): Row => ({
  ...row,
  consent: { ver: row.labelVer, scope: 'people', by: ALICE, at: T2 },
  consentTo: [{ userId: BOB, memberSince: memberSinceOf(session, BOB) }],
})

const cutFor = async (who: Reader): Promise<JoinCut | undefined> =>
  who.userId === BOB || who.everyMember === true ? { from: JOIN.getTime(), keep: new Set() } : undefined

const world = (rows: Row[], closures = false) => {
  const store = new Map(rows.map((r) => [String(r._id), r]))
  const deps: Partial<VisibilityDeps> = {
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
    canUseAgent: async () => true,
    canReadConversation: async () => undefined,
    canReadProject: async () => undefined,
    isServiceAgent: async () => false,
    sharedText: (text) => text,
    switchAt: async () => T0.getTime(),
    labelRule: async () => true,
    store: new VerdictStore(),
    joinCut: cutFor,
    ...(closures && { closures: memoryClosureStore(store) as never }),
  }
  configureVisibility(deps)
  return { store, deps }
}

/** Shown to them: whole, or its text as shared. */
const SHOWN = ['visible', 'consented']

const reader = (userId: string): Reader => ({ userId, orgId: ORG, member: true })

/** Alice's chat: a question and answer before Bob joined, then one built on it, one built on that, and one on nothing. */
const chat = () => {
  const q0 = question('What are the numbers?', T0)
  const a0 = answer(q0, '4, 8, 15.', T0)
  const q1 = question('@PipesHub list the numbers we discussed above', T2)
  const a1 = answer(q1, 'You discussed 4, 8 and 15.', T2, [a0])
  const card = { _id: nextId(), sessionId: ROOM, messageType: 'tool_call', requestedBy: ALICE, inReplyTo: q1._id, runId: 'run-a1', content: '', createdAt: T2 } as Row
  a1.runId = 'run-a1'
  const q2 = question('And add them up?', T2)
  const a2 = answer(q2, '27.', T2, [a1])
  const q3 = question('What is 2 + 2?', T2)
  const a3 = answer(q3, '4.', T2)
  return { q0, a0, q1, a1, card, q2, a2, q3, a3 }
}

describe('reader check: an answer from after a "from now on" add built on rows from before it', () => {
  afterEach(() => resetVisibility())

  for (const closures of [false, true]) {
    describe(closures ? 'read by closures' : 'read by the walk', () => {
      it('hides it as built on a hidden parent, with its card, at any depth; one built on nothing shows', async () => {
        const c = chat()
        const rows = [c.q0, c.a0, c.q1, c.a1, c.card, c.q2, c.a2, c.q3, c.a3]
        const w = world(rows, closures)
        if (closures) await rememberAnswerClosures(ORG, [c.a0, c.a1, c.a2, c.a3])
        const v = await visibleRows(reader(BOB), session, rows, { deps: w.deps, member: true })
        expect(v.get(String(c.q0._id))?.absent).to.equal(true)
        expect(v.get(String(c.a0._id))?.absent).to.equal(true)
        expect(v.get(String(c.q1._id))?.verdict).to.equal('visible')
        for (const row of [c.a1, c.card, c.a2]) {
          expect(v.get(String(row._id)), String(row.content)).to.include({ verdict: 'hidden', reason: 'parent' })
          expect(v.get(String(row._id))?.absent).to.equal(undefined)
        }
        expect(v.get(String(c.a3._id))?.verdict).to.equal('visible')
      })

      it('the earlier answer shared with them since: the later one shows', async () => {
        const c = chat()
        const shared = sharedWithBob(c.a0)
        const rows = [c.q0, shared, c.q1, c.a1, c.q2, c.a2]
        const w = world(rows, closures)
        if (closures) await rememberAnswerClosures(ORG, [shared, c.a1, c.a2])
        const v = await visibleRows(reader(BOB), session, rows, { deps: w.deps, member: true })
        for (const row of [shared, c.a1, c.a2]) expect(SHOWN).to.include(v.get(String(row._id))?.verdict)
      })

      it('the later answer shared with them itself: its text', async () => {
        const c = chat()
        const a1 = sharedWithBob(c.a1)
        const rows = [c.q0, c.a0, c.q1, a1]
        const w = world(rows, closures)
        if (closures) await rememberAnswerClosures(ORG, [c.a0, a1])
        const v = await visibleRows(reader(BOB), session, rows, { deps: w.deps, member: true })
        expect(SHOWN).to.include(v.get(String(a1._id))?.verdict)
      })
    })
  }

  it('an earlier answer off the page counts as well, read by its id', async () => {
    const c = chat()
    const w = world([c.q0, c.a0, c.q1, c.a1])
    const v = await visibleRows(reader(BOB), session, [c.q1, c.a1], { deps: w.deps, member: true })
    expect(v.get(String(c.a1._id))).to.include({ verdict: 'hidden', reason: 'parent' })
  })

  it('a parent that cannot be read counts as from before', async () => {
    const c = chat()
    const w = world([c.q1, c.a1])
    const v = await visibleRows(reader(BOB), session, [c.q1, c.a1], { deps: w.deps, member: true })
    expect(v.get(String(c.a1._id))?.verdict).to.equal('hidden')
  })

  it('Alice, who reads the whole chat, and Bob for his own answers, see them', async () => {
    const c = chat()
    const own = answer(c.q1, 'Yours.', T2, [c.a0], { requestedBy: BOB })
    const rows = [c.q0, c.a0, c.q1, c.a1, own]
    const w = world(rows)
    const forAlice = await visibleRows(reader(ALICE), session, rows, { deps: w.deps, member: true })
    for (const row of rows) expect(forAlice.get(String(row._id))?.verdict).to.equal('visible')
    const forBob = await visibleRows(reader(BOB), session, [own], { deps: w.deps, member: true })
    expect(forBob.get(String(own._id))?.verdict).to.equal('visible')
  })

  it('the reader that stands for every member is cut where the newest member starts', async () => {
    const c = chat()
    const rows = [c.q0, c.a0, c.q1, c.a1, c.q3, c.a3]
    const w = world(rows)
    const v = await visibleRows(everyMemberOf(ORG), session, rows, { deps: w.deps, member: true })
    expect(v.get(String(c.a0._id))?.absent).to.equal(true)
    expect(v.get(String(c.a1._id))?.verdict).to.equal('hidden')
    expect(v.get(String(c.a3._id))?.verdict).to.equal('visible')
  })

  it('a row that says not when it was written is not theirs (fail closed)', async () => {
    const q = question('When?', T2)
    delete q.createdAt
    const w = world([q])
    const v = await visibleRows(reader(BOB), session, [q], { deps: w.deps, member: true })
    expect(v.get(String(q._id))?.absent).to.equal(true)
  })

  it('a reply to a row from before the start names neither it nor its author', async () => {
    const c = chat()
    const reply = question('Replying to the old one.', T2, {
      authorUserId: ALICE,
      replyTo: { messageId: c.q0._id, authorUserId: ALICE, kind: 'message', excerpt: '' },
    })
    const quoting = question('Quoting it.', T2, {
      replyTo: { messageId: c.q0._id, authorUserId: ALICE, kind: 'message', excerpt: 'What are the numbers?' },
    })
    const w = world([c.q0, reply, quoting])
    const { rows } = await readerView(reader(BOB), session, [reply, quoting], { deps: w.deps, member: true })
    const shown = rows as Array<Record<string, { messageId?: unknown; authorUserId?: unknown; excerpt?: unknown }>>
    // A row the reader may not have at all leaves no quote behind: the reply reads as a reply to nothing.
    for (const row of shown) {
      expect(row.replyTo ?? {}).to.not.have.property('messageId')
      expect(row.replyTo ?? {}).to.not.have.property('authorUserId')
      expect(row.replyTo?.excerpt ?? '').to.equal('')
    }
  })
})
