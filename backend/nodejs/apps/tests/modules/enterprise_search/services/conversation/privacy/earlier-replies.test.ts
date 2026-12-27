import { expect } from 'chai'
import { labelContentHash } from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/label'
import { formatPreviousConversations } from '../../../../../../src/modules/enterprise_search/utils/utils'
import { NO_RECORD_OPTIONS } from '../../../../../../src/libs/utils/card-options-access'
import { VerdictStore } from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/verdict-store'
import {
  configureVisibility,
  includableRows,
  readerView,
  resetVisibility,
  type Reader,
  type ReaderRow,
  type ReaderSession,
  type VisibilityDeps,
} from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'

/** The replies a run gave before a message was added to it, as each reader of its answer is given them. */

const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const ROOM = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const DANA = 'd00000000000000000000001'
const CAROL = 'c00000000000000000000002'
const BOB = 'b00000000000000000000003'
const T0 = new Date('2026-10-01T10:00:00Z')
const T1 = new Date('2026-10-02T10:00:00Z')
const WHOLE = { recordIds: ['rec-R'], complete: true, callsCounted: true }
const QUOTE = 'Quoted excerpt:\n"""\nQUOTED WORDS\n"""\n\n'

type Row = ReaderRow & Record<string, unknown>

const sessionOf = (owner: string, ...others: string[]): ReaderSession => ({
  _id: ROOM,
  orgId: ORG,
  userId: owner,
  sharedWith: others.map((userId) => ({ userId, accessLevel: 'write', addedAt: T0 })),
})

const LAST = { type: 'text', content: 'quince', isFinal: true }
const input = (over: object = {}) => ({ type: 'user_input', content: `${QUOTE}Now say quince`, messageSeq: 1, ...over })

/** Dana's answer: a story, her added message, the last reply. Its label allows everyone in the chat. */
const answer = (over: Record<string, unknown> = {}, added: object = {}): Row => {
  const parts = (over.parts as unknown[] | undefined) ?? [
    { type: 'text', content: 'NARRATION' },
    { type: 'tool_call', toolName: 'knowledgegraph__search', status: 'completed', result: 'TOOL RESULT' },
    { type: 'text', content: 'THE STORY' },
    input(added),
    LAST,
  ]
  return {
    _id: '000000000000000000000001',
    sessionId: ROOM,
    orgId: ORG,
    messageType: 'bot_response',
    requestedBy: DANA,
    sourcesGiven: { recordIds: [], complete: true },
    content: 'quince',
    labelVer: 'v1',
    createdAt: T1,
    provenance: {
      v: 5,
      ver: 'v1',
      contentHash: labelContentHash('quince', parts as never),
      direct: { records: [], vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] },
      parents: [],
      complete: true,
      tagset: 1,
      pub: false,
    },
    ...over,
    parts,
  }
}

interface Asked {
  opens?: string[]
  session?: ReaderSession
  viewer?: Partial<Reader>
  failed?: boolean
  /** Every id the reader's access was asked for. */
  ids?: string[]
}

const depsOf = (row: Row, asked: Asked): Partial<VisibilityDeps> => ({
    readable: async (_reader, ids) => {
      asked.ids?.push(...ids)
      if (asked.failed) throw new Error('the access service is away')
      const opens = new Set(asked.opens ?? ['rec-R'])
      return { readable: new Set(ids.filter((id) => opens.has(id))), asked: new Set(ids), deleted: new Set(), failed: false, validUntil: Date.now() + 30_000 }
    },
    labels: async () => new Map([[String(row._id), row]]),
    runs: async () => [],
    canUseAgent: async () => false,
    canReadConversation: async () => undefined,
    canReadProject: async () => undefined,
    isServiceAgent: async () => false,
    switchAt: async () => T0.getTime(),
    labelRule: async () => true,
    store: new VerdictStore(),
})

/** What the next answer's model is told of `row`, for a turn `who` sends: who speaks, and the words. */
const told = async (who: string, row: Row, asked: Asked & { labelRule?: boolean } = {}): Promise<Array<[string, string]>> => {
  const session = asked.session ?? sessionOf(DANA, CAROL, BOB)
  const rows = await includableRows({ userId: who, orgId: ORG, ...asked.viewer }, session, [row], {
    deps: { ...depsOf(row, asked), labelRule: async () => asked.labelRule ?? true },
    member: true,
    ownerId: String(session.userId),
    unfiltered: [row],
    // In a chat where the label rule holds, another person's answer goes only when it is replied to or restricts nobody.
    replyTargetId: String(row._id),
  })
  return formatPreviousConversations(rows as never, NO_RECORD_OPTIONS).map((turn) => [turn.role, turn.content])
}

const read = async (who: string, row: Row, asked: Asked = {}): Promise<Record<string, unknown>> => {
  const session = asked.session ?? sessionOf(DANA, CAROL, BOB)
  const deps = depsOf(row, asked)
  const { rows } = await readerView({ userId: who, orgId: ORG, ...asked.viewer }, session, [row], {
    deps,
    member: true,
    ownerId: String(session.userId),
    perRecordView: async <M extends object>(list: M[]): Promise<M[]> => list,
  })
  return rows[0] as Record<string, unknown>
}
const textOf = (view: Record<string, unknown>): string => JSON.stringify(view)

describe("what the next answer is told of a turn that took a message", () => {
  afterEach(() => resetVisibility())
  const EXCHANGE = [['bot_response', 'THE STORY'], ['user_query', 'Now say quince'], ['bot_response', 'quince']]
  const LAST_ONLY = [['bot_response', 'quince']]

  for (const labelRule of [true, false])
    it(`another person's: the whole exchange while each source is open to who asks now, else the last reply at most (label rule: ${String(labelRule)})`, async () => {
      expect(await told(BOB, answer({ sourcesRead: WHOLE }), { labelRule })).to.deep.equal(EXCHANGE)
      for (const [row, asked] of [
        [answer({ sourcesRead: WHOLE }), { opens: [] }],
        [answer({ sourcesRead: WHOLE }), { failed: true }],
        [answer({ sourcesRead: { ...WHOLE, complete: false } }), {}],
        [answer({ sourcesRead: undefined }), {}],
      ] as const)
        expect(JSON.stringify(await told(BOB, row, { ...asked, labelRule }))).to.not.match(/STORY|Now say|QUOTED|NARRATION|TOOL/)
    })

  it("a copy of another person's answer: the replies it was copied with, while its reader can open its sources", async () => {
    const mine = { session: sessionOf(BOB) }
    const copy = (): Row =>
      answer({ requestedBy: BOB, copied: true, sourcesRead: WHOLE, parts: [{ type: 'text', content: 'THE STORY' }, { ...input({ askedBy: DANA }), content: 'Now say quince' }, LAST] })
    expect(await told(BOB, copy(), mine)).to.deep.equal(EXCHANGE)
    expect(JSON.stringify(await told(BOB, copy(), { ...mine, opens: [] }))).to.not.match(/STORY|Now say/)
  })

  it('an answer with no added message is told as before', async () => {
    expect(await told(BOB, answer({ sourcesRead: WHOLE, parts: [LAST] }))).to.deep.equal(LAST_ONLY)
  })
})

describe('replies an answer gave before its last one, by reader', () => {
  afterEach(() => resetVisibility())

  it('the asker is given them all, whatever is known of what the run read', async () => {
    for (const sourcesRead of [undefined, WHOLE, { ...WHOLE, recordIds: ['rec-closed'] }]) {
      const mine = textOf(await read(DANA, answer({ sourcesRead })))
      expect(mine).to.include('THE STORY')
      expect(mine).to.include('QUOTED WORDS')
      expect(mine).to.include('quince')
    }
  })

  it('another person is given them when the list is all the run read and each of it is open to them', async () => {
    const view = await read(BOB, answer({ sourcesRead: WHOLE }))
    expect(view.content).to.equal('quince')
    expect(view.parts).to.deep.equal([
      { type: 'text', content: 'THE STORY' },
      { type: 'user_input', content: 'Now say quince', messageSeq: 1, askedByOther: true },
      LAST,
    ])
    expect(view.activityWithheld, 'the search is still left out').to.equal(true)
    expect(textOf(view)).to.not.match(/NARRATION|TOOL RESULT|QUOTED/)
  })

  it('a run that read nothing, and says so, gives them to everyone in the chat', async () => {
    const view = await read(BOB, answer({ sourcesRead: { recordIds: [], complete: true, callsCounted: true } }), { opens: [] })
    expect(textOf(view)).to.include('THE STORY')
  })

  it('one source closed to them leaves the last reply', async () => {
    const view = await read(BOB, answer({ sourcesRead: { ...WHOLE, recordIds: ['rec-R', 'rec-closed'] } }))
    expect(view.content).to.equal('quince')
    expect(view.parts).to.deep.equal([LAST])
    expect(view.activityWithheld).to.equal(true)
  })

  it('a list that does not say it counts every call leaves the last reply', async () => {
    const before = { recordIds: ['rec-R'], complete: true }
    for (const sourcesRead of [before, { ...before, callsCounted: 'yes' }])
      expect((await read(BOB, answer({ sourcesRead }))).parts, JSON.stringify(sourcesRead)).to.deep.equal([LAST])
  })

  it('no list leaves the last reply', async () => {
    for (const sourcesRead of [undefined, null])
      expect((await read(BOB, answer({ sourcesRead }))).parts, String(sourcesRead)).to.deep.equal([LAST])
  })

  // A reader who did not ask needs the answer's steps to allow it beside its label (`labelMayLack`): these lists say, or
  // may say, that a step read more than they name, so the last reply is kept from them too.
  it('an incomplete list, or one that names something nobody can check, leaves nothing of the answer', async () => {
    const lists: unknown[] = [
      'rec-R',
      { ...WHOLE, complete: false },
      { ...WHOLE, recordIds: undefined },
      { ...WHOLE, recordIds: ['rec-R', 7] },
      { ...WHOLE, recordIds: ['rec-R', ''] },
      { ...WHOLE, recordIds: ['rec-R', 'live:1'] },
    ]
    for (const sourcesRead of lists) {
      const view = await read(BOB, answer({ sourcesRead }), { opens: ['rec-R', 'live:1', ''] })
      expect(view.parts, JSON.stringify(sourcesRead)).to.deep.equal([])
      expect(textOf(view), JSON.stringify(sourcesRead)).to.not.match(/quince|STORY|QUOTED|TOOL RESULT/)
    }
  })

  it('a memory that reached the run leaves the last reply: no list of records names it', async () => {
    const view = await read(BOB, answer({ sourcesRead: { ...WHOLE, memories: true } }))
    expect(view.parts).to.deep.equal([LAST])
  })

  it('an access service that does not answer leaves the last reply', async () => {
    expect((await read(BOB, answer({ sourcesRead: WHOLE }), { failed: true })).parts).to.deep.equal([LAST])
  })

  it('a file of the added message is there only for who can open it', async () => {
    const files = { attachments: [{ recordId: 'rec-F', recordName: 'PLAN.pdf' }, { recordName: 'NO ID.pdf' }] }
    const row = answer({ sourcesRead: WHOLE }, files)
    const without = await read(BOB, row)
    expect(textOf(without)).to.include('THE STORY')
    expect(textOf(without)).to.not.match(/PLAN|NO ID/)
    const withIt = await read(BOB, row, { opens: ['rec-R', 'rec-F'] })
    expect(textOf(withIt)).to.include('PLAN.pdf')
    expect(textOf(withIt)).to.not.include('NO ID')
  })

  it('a file of a message that an earlier reply came after, closed to them or with no id, leaves the last reply', async () => {
    const row = (attachments?: object[], more: object = {}) =>
      answer({
        sourcesRead: WHOLE,
        parts: [{ type: 'text', content: 'THE STORY' }, input({ attachments }), { type: 'text', content: 'FROM THE FILE' }, input({ messageSeq: 2, ...more }), LAST],
      })
    const file = { recordId: 'rec-F', recordName: 'PLAN.pdf' }
    expect((await read(BOB, row([file]))).parts, 'closed').to.deep.equal([LAST])
    expect((await read(BOB, row([{ recordName: 'NO ID.pdf' }]))).parts, 'no id').to.deep.equal([LAST])
    expect(textOf(await read(BOB, row([file]), { opens: ['rec-R', 'rec-F'] })), 'open').to.match(/STORY.*PLAN.*FROM THE FILE/)
    expect(textOf(await read(BOB, row(undefined, { attachments: [file] }))), 'only the last reply came after it').to.include('FROM THE FILE')
    expect(textOf(await read(DANA, row([file]))), 'her own').to.include('FROM THE FILE')
  })

  it('a message the run never took is no part of what others are given', async () => {
    const row = answer({ sourcesRead: WHOLE, parts: [{ type: 'text', content: 'THE STORY' }, input(), LAST, { type: 'user_input', content: 'NEVER TAKEN', consumed: false }] })
    expect(textOf(await read(BOB, row))).to.not.include('NEVER TAKEN')
  })

  it('a hidden answer stays hidden as a whole, though everything on its list is open', async () => {
    const row = answer({ sourcesRead: WHOLE })
    ;(row.provenance as { direct: { records: string[] } }).direct.records = ['rec-closed']
    const view = await read(BOB, row)
    expect(view.answerHidden).to.not.equal(undefined)
    expect(textOf(view)).to.not.match(/STORY|quince/)
  })

  it('an answer shared with them is given as its share: the last reply', async () => {
    configureVisibility({ sharedText: (text) => text })
    const row = answer({ sourcesRead: WHOLE, consent: { by: DANA, at: T1, ver: 'v1', scope: 'everyone' } })
    ;(row.provenance as { direct: { records: string[] } }).direct.records = ['rec-closed']
    const view = await read(BOB, row)
    expect([view.sharedWithYou, view.content]).to.deep.equal([true, 'quince'])
    expect(textOf(view)).to.not.include('STORY')
  })

  it('the reader that stands for every member asks nothing and is given the last reply', async () => {
    const ids: string[] = []
    const view = await read(BOB, answer({ sourcesRead: WHOLE }), { ids, viewer: { everyMember: true } })
    expect(textOf(view)).to.not.include('STORY')
    expect(ids).to.deep.equal([])
  })

  describe("a copy of Dana's answer in Bob's own chat", () => {
    /** The copy: a row that names nobody, so it is Bob's; its added message names Dana. */
    const copy = (sourcesRead: unknown) =>
      answer({ requestedBy: undefined, sourcesRead, parts: [{ type: 'text', content: 'THE STORY' }, input({ content: 'Now say quince', askedBy: DANA }), LAST] })
    const mine = { session: sessionOf(BOB, CAROL) }

    it('Bob is given her replies by the rule for another person, not as his own', async () => {
      const open = await read(BOB, copy(WHOLE), mine)
      expect(open.parts).to.deep.include({ type: 'user_input', content: 'Now say quince', messageSeq: 1, askedByOther: true })
      expect(textOf(open)).to.include('THE STORY')
      // He could open the source when he made the copy, and cannot now.
      const closed = await read(BOB, copy(WHOLE), { ...mine, opens: [] })
      expect(closed.content).to.equal('quince')
      expect(textOf(closed)).to.not.include('STORY')
    })

    it('Carol, with whom he shares it on, is given them only when she can open what the run read', async () => {
      const open = await read(CAROL, copy(WHOLE), mine)
      expect(open.parts).to.deep.include({ type: 'user_input', content: 'Now say quince', messageSeq: 1, askedByOther: true })
      expect(textOf(await read(CAROL, copy(WHOLE), { ...mine, opens: [] }))).to.not.include('STORY')
      expect(textOf(await read(CAROL, copy(undefined), mine))).to.not.include('STORY')
    })

    it('Dana herself, with whom he shares it, is given them by the same rule', async () => {
      const back = { session: sessionOf(BOB, DANA) }
      expect(textOf(await read(DANA, copy(WHOLE), back))).to.include('THE STORY')
      expect(textOf(await read(DANA, copy(undefined), back))).to.not.include('STORY')
      expect((await read(DANA, copy(WHOLE), back)).parts).to.deep.include({ type: 'user_input', content: 'Now say quince', messageSeq: 1, askedByOther: false })
    })

    it('who added the message is told to nobody, on a hidden answer neither', async () => {
      for (const who of [BOB, CAROL])
        for (const row of [copy(WHOLE), copy(undefined), { ...copy(WHOLE), sourceRemoved: true }])
          for (const asked of [mine, { ...mine, opens: [] }])
            expect(JSON.stringify((await read(who, row, asked)).parts ?? [])).to.not.include(DANA)
    })
  })
})
