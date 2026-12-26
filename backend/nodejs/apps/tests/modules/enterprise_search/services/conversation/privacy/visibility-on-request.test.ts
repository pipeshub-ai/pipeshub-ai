import { expect } from 'chai'
import {
  includableRows,
  memberSinceOf,
  onRequestOf,
  type IncludableOptions,
  type JoinCut,
  type Reader,
  type ReaderRow,
  type ReaderSession,
  type VisibilityDeps,
} from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { VerdictStore } from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/verdict-store'
import { labelContentHash } from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/label'
import { formatPreviousConversations } from '../../../../../../src/modules/enterprise_search/utils/utils'

/**
 * `includableRows` with `onRequest`: where others read the chat, an earlier answer's words go beside its withheld row,
 * for a run that asks for them, unless the question replies to it or everyone is shown it whatever they open. Dana owns
 * the chat and opens R; Carol opens R too; Bob opens nothing.
 */

const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const ROOM = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const DANA = 'd00000000000000000000001'
const CAROL = 'c00000000000000000000002'
const BOB = 'b00000000000000000000003'
const R = 'rec-R'
const T0 = new Date('2026-10-01T10:00:00Z')
const T1 = new Date('2026-10-02T10:00:00Z')
const JOIN = new Date('2026-10-03T10:00:00Z')
const T2 = new Date('2026-10-04T10:00:00Z')
const WORDS = 'CNRY the margin is 41%.'

type Row = ReaderRow & Record<string, unknown>

const session: ReaderSession = {
  _id: ROOM,
  orgId: ORG,
  userId: DANA,
  sharedWith: [
    { userId: CAROL, accessLevel: 'write', addedAt: T0 },
    { userId: BOB, accessLevel: 'write', addedAt: T0 },
  ],
}
const alone: ReaderSession = { ...session, sharedWith: [] }

let n = 0
const nextId = (): string => (++n).toString(16).padStart(24, '0')

const base = (over: Record<string, unknown>): Row => ({ _id: nextId(), sessionId: ROOM, orgId: ORG, createdAt: T1, ...over })
const question = (content: string, authorUserId = DANA, over: Record<string, unknown> = {}): Row => base({ messageType: 'user_query', authorUserId, content, ...over })

/** An answer as the save stores it: its label bound to its version and its text. */
const answer = (content: string, { by = DANA, records = [] as string[], parents = [] as Row[], over = {} as Record<string, unknown> } = {}): Row => {
  const labelVer = nextId()
  const parts = (over.parts as unknown[] | undefined) ?? [{ type: 'text', content }]
  return base({
    messageType: 'bot_response',
    requestedBy: by,
    content,
    parts,
    labelVer,
    provenance: {
      v: 5,
      ver: labelVer,
      contentHash: labelContentHash(content, parts),
      direct: { records, vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] },
      parents: parents.map((p) => ({ id: String(p._id), ver: p.labelVer as string, mode: 'text' })),
      complete: true,
      tagset: 1,
      pub: records.length === 0 && parents.length === 0,
    },
    ...over,
  })
}

const depsFor = (rows: Row[], over: Partial<VisibilityDeps> = {}, opens: Record<string, string[]> = { [DANA]: [R], [CAROL]: [R] }): Partial<VisibilityDeps> => {
  const store = new Map(rows.map((r) => [String(r._id), r]))
  return {
    readable: async (who, ids) => ({
      readable: new Set(ids.filter((id) => (opens[who.userId] ?? []).includes(id))),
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
    sharedText: (text) => text.replace(/\[[^\]]*\]\([^)]*\)/g, ''),
    switchAt: async () => T0.getTime(),
    labelRule: async () => true,
    store: new VerdictStore(),
    ...over,
  }
}

/** What `who`'s run is given of `rows` when it may ask for any answer. */
const given = async (who: string, rows: Row[], opts: IncludableOptions = {}, chat = session): Promise<Row[]> =>
  (await includableRows({ userId: who, orgId: ORG } as Reader, chat, rows, { onRequest: () => true, ...opts, deps: opts.deps ?? depsFor(rows) })) as Row[]

const seals = ['_ref', '_ver', '_pub', '_viaShare']

/** The row holds none of the words but in its mark, and no seal; the mark is what `expected` says. */
const goesOnRequest = (row: Row | undefined, expected: Record<string, unknown>): void => {
  const { _onRequest: mark, ...rest } = row ?? ({} as Row)
  expect(rest._withheld).to.equal(true)
  expect(rest.content).to.equal('')
  expect(JSON.stringify(rest)).to.not.include('CNRY')
  for (const seal of seals) expect(rest).to.not.have.property(seal)
  expect(mark).to.deep.equal(expected)
}
const holdsNothing = (row: Row | undefined): void => {
  expect(row?._withheld).to.equal(true)
  expect(row).to.not.have.property('_onRequest')
  expect(JSON.stringify(row)).to.not.include('CNRY')
}
const isWhole = (row: Row | undefined, stored: Row, pub: boolean): void => {
  expect(row).to.include({ content: stored.content, _ref: stored._id, _ver: stored.labelVer, _pub: pub })
  expect(row).to.not.have.any.keys('_withheld', '_onRequest')
}

describe('includableRows, onRequest: where others read the chat, an earlier answer waits beside its row until its run asks', () => {
  it("the sender's own answer: its words and its seal in the mark, nothing of either in the row, whatever fields it has", async () => {
    const q = question('What is the margin?')
    const a = answer(WORDS, {
      records: [R],
      over: {
        parts: [{ type: 'tool_call', toolName: 'search', result: WORDS }, { type: 'text', content: WORDS }],
        tools: [{ toolResult: WORDS }],
        referenceData: [{ name: WORDS }],
        attachments: [{ recordName: WORDS }],
        citations: [{ content: WORDS }],
        reasoning: [WORDS],
      },
    })
    const [asked, row] = await given(DANA, [q, a])
    expect(asked).to.include({ content: 'What is the margin?', _ref: q._id })
    goesOnRequest(row, { content: WORDS, _ref: a._id, _ver: a.labelVer, _pub: false })
  })

  it("another person's answer the sender can see: its text; one they can't see: nothing", async () => {
    const a = answer(WORDS, { records: [R] })
    goesOnRequest((await given(CAROL, [a]))[0], { content: WORDS, _ref: a._id, _ver: a.labelVer, _pub: false })
    holdsNothing((await given(BOB, [a]))[0])
  })

  it('one shared with the sender: the text the share shows, marked as read through it', async () => {
    const plain = answer(`${WORDS}[1](https://app.example/record/rec-R)`, { records: [R] })
    const a = { ...plain, consent: { ver: plain.labelVer, scope: 'people', by: DANA, at: T1 }, consentTo: [{ userId: BOB, memberSince: memberSinceOf(session, BOB) }] }
    goesOnRequest((await given(BOB, [a]))[0], { content: WORDS, _ref: a._id, _ver: a.labelVer, _pub: false, _viaShare: true })
  })

  it("a shared copy: its text and the question shared with it; its sharer's own is not marked as read through a share", async () => {
    const copy = base({ messageType: 'shared_answer', authorUserId: DANA, content: WORDS, sharedQuestion: 'CNRY what is it?', sharedFrom: { sessionId: 'x', messageId: 'y', ver: 'z', on: [] } })
    const mark = { content: WORDS, question: 'CNRY what is it?', _ref: copy._id, _ver: 'legacy', _pub: false }
    goesOnRequest((await given(BOB, [copy]))[0], { ...mark, _viaShare: true })
    goesOnRequest((await given(DANA, [copy]))[0], mark)
  })

  it('the answer the question replies to goes whole, with its card', async () => {
    const a = answer(WORDS, { records: [R], over: { runId: 'run-1' } })
    const card = base({ messageType: 'tool_call', requestedBy: DANA, runId: 'run-1', content: 'pick one' })
    const [row, itsCard] = await given(DANA, [a, card], { replyTargetId: String(a._id) })
    isWhole(row, a, false)
    expect(itsCard).to.include({ content: 'pick one' })
  })

  it("a card of a run whose answer waits holds nothing, whether it names its run or only sits in its turn", async () => {
    const q = question('Price the deal')
    const a = answer(WORDS, { records: [R], over: { runId: 'run-1' } })
    const named = base({ messageType: 'tool_call', requestedBy: DANA, runId: 'run-1', content: 'CNRY pick one', tools: [{ toolResult: 'CNRY' }] })
    const unnamed = base({ messageType: 'tool_call', requestedBy: DANA, content: 'CNRY pick two', tools: [{ toolResult: 'CNRY' }] })
    for (const rows of [[q, named, unnamed, a], [q, a, named, unnamed]]) {
      const out = await given(DANA, rows)
      for (const card of [named, unnamed]) holdsNothing(out.find((r) => r._id === card._id))
    }
  })

  describe('an answer that restricts nobody', () => {
    it('goes whole, whoever asked it', async () => {
      const a = answer('Two plus two is four.')
      for (const who of [DANA, BOB]) isWhole((await given(who, [a]))[0], a, true)
    })

    const cut = async (who: Reader): Promise<JoinCut | undefined> => (who.everyMember === true || who.userId === BOB ? { from: JOIN.getTime(), keep: new Set() } : undefined)

    it("waits when it is from before the newest member's view of the chat starts, or built on one that is", async () => {
      const before = answer('CNRY four.')
      const built = answer('CNRY that makes eight.', { parents: [before], over: { createdAt: T2 } })
      const after = answer('Nine.', { over: { createdAt: T2 } })
      const rows = [before, built, after]
      const out = await given(DANA, rows, { deps: depsFor(rows, { joinCut: cut }) })
      goesOnRequest(out[0], { content: before.content, _ref: before._id, _ver: before.labelVer, _pub: true })
      goesOnRequest(out[1], { content: built.content, _ref: built._id, _ver: built.labelVer, _pub: true })
      isWhole(out[2], after, true)
    })

    it("waits when where a member's view starts can't be read", async () => {
      const a = answer('CNRY four.')
      const joinCut = async (who: Reader): Promise<JoinCut | undefined> => {
        if (who.everyMember === true) throw new Error('down')
        return undefined
      }
      goesOnRequest((await given(DANA, [a], { deps: depsFor([a], { joinCut }) }))[0], { content: a.content, _ref: a._id, _ver: a.labelVer, _pub: true })
    })

    it('a member who came "from now on" is given nothing from before they came', async () => {
      const before = answer('CNRY four.')
      expect(await given(BOB, [before], { deps: depsFor([before], { joinCut: cut }) })).to.deep.equal([])
    })
  })

  describe("what the sender can't be given waits for nobody", () => {
    it('their own answer once they lost what it used, or while the check cannot run', async () => {
      const a = answer(WORDS, { records: [R] })
      holdsNothing((await given(DANA, [a], { deps: depsFor([a], {}, {}) }))[0])
      const failing: Partial<VisibilityDeps> = {
        readable: async () => ({ readable: new Set(), asked: new Set(), deleted: new Set(), failed: true, validUntil: Date.now() + 5000 }),
      }
      for (const who of [DANA, CAROL]) holdsNothing((await given(who, [a], { deps: depsFor([a], failing) }))[0])
    })

    it('their own answer built on one they no longer see', async () => {
      const closed = answer(WORDS, { by: CAROL, records: ['rec-other'] })
      const mine = answer('CNRY built on it.', { by: BOB, parents: [closed] })
      holdsNothing((await given(BOB, [mine], { deps: depsFor([closed, mine]) }))[0])
    })

    it('one shared with them whose run waits on its card', async () => {
      const approval = { approvalId: 'ap-1', serverName: 'Jira', toolName: 'create_issue', kind: 'write', expiresAt: Date.now() + 60_000 }
      const parts = [{ type: 'tool_call', toolCallId: 'c1', toolName: 'mcp_jira_create_issue', status: 'awaiting_approval', approval }, { type: 'text', content: WORDS }]
      const plain = answer(WORDS, { records: [R], over: { parts } })
      const a = { ...plain, consent: { ver: plain.labelVer, scope: 'everyone', by: DANA, at: T1 } }
      holdsNothing((await given(BOB, [a]))[0])
    })

    it("one kept to the users of an agent the turn is not kept to is no part of the history", async () => {
      const a = answer(WORDS, { over: { agentUsersOnly: ['agent-1'] } })
      expect(await given(DANA, [a], { keptTo: [] })).to.deep.equal([])
    })

    it('one with no words, and one an earlier filter emptied', async () => {
      const blank = answer('  ', { records: [R] })
      const emptied = { ...answer(WORDS, { records: [R] }), content: '', answerHidden: { restricted: true } }
      for (const a of [blank, emptied]) expect((await given(DANA, [a]))[0]).to.not.have.property('_onRequest')
    })
  })

  describe('answers from before labels', () => {
    const old = (content: string, over: Record<string, unknown> = {}): Row => base({ messageType: 'bot_response', requestedBy: DANA, content, createdAt: new Date(T0.getTime() - 1000), ...over })
    // Bob and Carol were in the chat before the rules started.
    const deps = (rows: Row[]) => depsFor(rows, { switchAt: async () => T1.getTime(), perRecordView: async (_who, seen) => [...seen] })

    it('one every member could read then waits as its text; one that names a source is not given', async () => {
      const q = question('When is it?', DANA, { createdAt: T0 })
      const read = old(WORDS)
      const named = old('CNRY from the deck', { citations: [{ recordId: R }] })
      const out = await given(DANA, [q, read, question('And this?'), named], { deps: deps([q, read, named]) })
      goesOnRequest(out[1], { content: WORDS, _ref: read._id, _ver: 'legacy', _pub: false })
      holdsNothing(out[3])
    })
  })

  it("the words are those of the version named: a row read before it was written again keeps its own version", async () => {
    const was = answer(WORDS, { records: [R] })
    const now = { ...answer('CNRY again', { records: [R] }), _id: was._id }
    const stored = { ...now, labelHistory: [{ ver: was.labelVer, provenance: was.provenance, contentHash: labelContentHash(WORDS, was.parts) }] }
    const mark = onRequestOf((await given(DANA, [was], { deps: depsFor([stored]) }))[0] ?? {})
    expect([mark?.content, mark?._ver]).to.deep.equal([WORDS, was.labelVer])
  })

  it('at most the newest 30 answers and 200,000 letters', async () => {
    const thirtyOne = Array.from({ length: 31 }, (_, i) => answer(`CNRY ${String(i)}`, { records: [R] }))
    const many = await given(DANA, thirtyOne)
    expect(many.map((r) => onRequestOf(r) !== undefined)).to.deep.equal([false, ...Array.from({ length: 30 }, () => true)])
    holdsNothing(many[0])

    const long = [100_000, 60_000, 100_000, 100_000].map((size) => answer('x'.repeat(size), { records: [R] }))
    expect((await given(DANA, long)).map((r) => onRequestOf(r)?.content.length)).to.deep.equal([undefined, undefined, 100_000, 100_000])
  })

  describe('one that reached the sender through a share', () => {
    const shared = (over: Record<string, unknown> = {}): Row => {
      const a = answer(WORDS, { records: [R], over })
      return { ...a, consent: { ver: a.labelVer, scope: 'everyone', by: DANA, at: T1 } }
    }

    it("waits, marked, beside the sender's own answer that repeats it, waiting too or replied to: a send can be compared with both", async () => {
      const theirs = shared()
      const own = answer(`It says: ${WORDS}`, { by: BOB, parents: [theirs] })
      const waits = { content: WORDS, _ref: theirs._id, _ver: theirs.labelVer, _pub: false, _viaShare: true }
      const both = await given(BOB, [theirs, own])
      goesOnRequest(both[0], waits)
      goesOnRequest(both[1], { content: own.content, _ref: own._id, _ver: own.labelVer, _pub: false })
      const replied = await given(BOB, [theirs, own], { replyTargetId: String(own._id) })
      goesOnRequest(replied[0], waits)
      isWhole(replied[1], own, false)
    })

    for (const [name, newer, still] of [['answers', Array.from({ length: 31 }, () => 'CNRY'), 30], ['letters', ['x'.repeat(200_001)], 0]] as const) {
      it(`comes along however many ${name} are newer`, async () => {
        const theirs = shared()
        const rows = [theirs, ...newer.map((words) => answer(words, { by: BOB, parents: [theirs] }))]
        const waiting = (await given(BOB, rows)).map((r) => onRequestOf(r)?._viaShare === true)
        expect(waiting[0]).to.equal(true)
        expect((await given(BOB, rows)).slice(1).filter((r) => onRequestOf(r) !== undefined)).to.have.length(still)
      })
    }
  })

  it('questions, notes and system lines go as they always did', async () => {
    const rows = [question('one'), question('two', BOB), base({ messageType: 'note', authorUserId: BOB, content: 'a note' }), base({ messageType: 'system', content: 'Bob was added' })]
    expect(await given(DANA, rows)).to.deep.equal(await includableRows({ userId: DANA, orgId: ORG }, session, rows, { deps: depsFor(rows) }))
  })

  it('nobody is asked who else sees an answer', async () => {
    const a = answer(WORDS, { records: [R] })
    const failed = base({ messageType: 'error', requestedBy: DANA, content: 'It failed' })
    let asked = 0
    await given(DANA, [a, failed], { deps: depsFor([a, failed], { seenByAll: async () => ((asked += 1), new Set()) }) })
    expect(asked).to.equal(0)
  })

  it('an answer the run may not ask for goes as it always did, and its card with it', async () => {
    const turn = (runId: string): Row[] => [
      question('Price the deal'),
      answer(WORDS, { records: [R], over: { runId } }),
      base({ messageType: 'tool_call', requestedBy: DANA, runId, content: 'CNRY pick one' }),
    ]
    const rows = [...turn('run-1'), ...turn('run-2')]
    const [first, second] = [String(rows[1]?._id), String(rows[4]?._id)]
    for (const seen of [[first], []]) {
      const asked: unknown[] = []
      const deps = depsFor(rows, { seenByAll: async (_who, _chat, of) => (asked.push(...of.map((r) => r._id)), new Set(seen)) })
      const out = await given(DANA, rows, { onRequest: (id) => id === second, deps })
      expect(asked).to.deep.equal([first])
      expect(out.slice(0, 3)).to.deep.equal((await includableRows({ userId: DANA, orgId: ORG }, session, rows, { deps })).slice(0, 3))
      expect(JSON.stringify(out.slice(0, 3)).includes('CNRY')).to.equal(seen.length > 0)
      goesOnRequest(out[4], { content: WORDS, _ref: second, _ver: rows[4]?.labelVer, _pub: false })
      holdsNothing(out[5])
    }
  })

  it('a chat nobody else reads, a chat not judged by labels, and every chat without the option: nothing changes', async () => {
    const q = question('What is the margin?')
    const a = answer(WORDS, { records: [R], over: { runId: 'run-1' } })
    const card = base({ messageType: 'tool_call', requestedBy: DANA, runId: 'run-1', content: 'pick one' })
    const rows = [q, a, card]
    const without = (chat: ReaderSession, deps = depsFor(rows)) => includableRows({ userId: DANA, orgId: ORG }, chat, rows, { deps })
    const byRecord = depsFor(rows, { labelRule: async () => false })
    expect(await given(DANA, rows, {}, alone)).to.deep.equal(await without(alone))
    expect(await given(DANA, rows, { deps: byRecord })).to.deep.equal(await without(session, byRecord))
    for (const row of await given(DANA, rows, { onRequest: undefined })) expect(row).to.not.have.property('_onRequest')
    isWhole((await without(session) as Row[])[1], a, false)
  })

  it('the history as it is formatted for the AI service holds nothing of the mark: whoever sends it must name it', async () => {
    const a = answer(WORDS, { records: [R] })
    const sent = formatPreviousConversations((await given(DANA, [question('What is it?'), a])) as never)
    expect(sent.map((r) => r.content)).to.deep.equal(['What is it?', ''])
    expect(JSON.stringify(sent)).to.not.include('CNRY').and.not.include('_onRequest')
  })
})
