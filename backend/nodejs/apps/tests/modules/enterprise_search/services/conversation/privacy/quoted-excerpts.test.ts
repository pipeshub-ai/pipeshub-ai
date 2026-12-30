import { expect } from 'chai'
import {
  configureVisibility,
  readerView,
  resetVisibility,
  withoutQuotedExcerpt,
  type Reader,
  type ReaderRow,
  type ReaderSession,
  type VisibilityDeps,
} from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { VerdictStore } from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/verdict-store'
import { labelContentHash } from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/label'
import { formatUntrustedThreadContextQuery } from '../../../../../../src/integrations/slack-bot/src/helpers'

/** What a reader is given of a quote's words: a question's own words only, and a shared answer's as text only. */

const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const ROOM = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const DANA = 'd00000000000000000000001'
const CAROL = 'c00000000000000000000002'
const BOB = 'b00000000000000000000003'
const R = 'rec-R'
const OPENS: Record<string, string[]> = { [DANA]: [R], [CAROL]: [R], [BOB]: [] }
const T0 = new Date('2026-10-01T10:00:00Z')
const T1 = new Date('2026-10-02T10:00:00Z')
const HEADER = 'Quoted excerpt:\n"""\n'
const FOOTER = '\n"""\n\n'

const session: ReaderSession = {
  _id: ROOM,
  orgId: ORG,
  userId: DANA,
  sharedWith: [
    { userId: CAROL, accessLevel: 'write', addedAt: T0 },
    { userId: BOB, accessLevel: 'write', addedAt: T0 },
  ],
}
const reader = (userId: string): Reader => ({ userId, orgId: ORG })

let n = 0
const nextId = (): string => (++n).toString(16).padStart(24, '0')

const answer = (content: string, over: Record<string, unknown> = {}): ReaderRow & Record<string, unknown> => {
  const labelVer = nextId()
  const parts = [{ type: 'text', content }]
  return {
    _id: nextId(),
    sessionId: ROOM,
    orgId: ORG,
    messageType: 'bot_response',
    requestedBy: DANA,
    content,
    parts,
    labelVer,
    createdAt: T1,
    provenance: {
      v: 5,
      ver: labelVer,
      contentHash: labelContentHash(content, parts),
      direct: { records: [R], vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] },
      parents: [],
      complete: true,
      tagset: 1,
      pub: false,
    },
    ...over,
  }
}

const question = (content: string, authorUserId = DANA, over: Record<string, unknown> = {}): ReaderRow & Record<string, unknown> => ({
  _id: nextId(),
  sessionId: ROOM,
  messageType: 'user_query',
  authorUserId,
  content,
  createdAt: T1,
  ...over,
})

const depsOver = (rows: ReaderRow[]): Partial<VisibilityDeps> => {
  const store = new Map<string, ReaderRow>(rows.map((r) => [String(r._id), r]))
  return {
    readable: async (who, ids) => {
      const opens = new Set(OPENS[who.userId] ?? [])
      return { readable: new Set(ids.filter((id) => opens.has(id))), asked: new Set(ids), deleted: new Set(), failed: false, validUntil: Date.now() + 30_000 }
    },
    labels: async (_org, ids) => new Map(ids.flatMap((id) => (store.has(id) ? [[id, store.get(id) as ReaderRow]] : []))),
    runs: async () => [],
    canUseAgent: async () => false,
    canReadConversation: async () => undefined,
    canReadProject: async () => undefined,
    isServiceAgent: async () => false,
    switchAt: async () => T0.getTime(),
    labelRule: async () => true,
    store: new VerdictStore(),
  }
}

const view = async (who: string, rows: ReaderRow[], all: ReaderRow[] = rows) =>
  (
    await readerView(reader(who), session, rows, {
      deps: depsOver(all),
      member: true,
      perRecordView: async <M extends object>(list: M[]): Promise<M[]> => list,
    })
  ).rows as Array<Record<string, unknown>>

describe('quoted words a reader is given', () => {
  afterEach(() => resetVisibility())

  describe('withoutQuotedExcerpt', () => {
    it('an excerpt holding the closing mark gives others none of its words, only the question after the last mark', () => {
      const excerpt = 'def plan():\n"""\nThe board deck\n"""\n\nreturn "R says revenue grew"'
      expect(withoutQuotedExcerpt(`${HEADER}${excerpt}${FOOTER}Is this right?`)).to.equal('Is this right?')
    })

    it('a quote that never closes, or one cut short by a trim, leaves nothing', () => {
      expect(withoutQuotedExcerpt(`${HEADER}R says revenue grew`)).to.equal('')
      expect(withoutQuotedExcerpt(`${HEADER}R says revenue grew${FOOTER}`.trimEnd())).to.equal('')
    })
  })

  it("Bob gets Dana's quoting question without any of the excerpt's words; Dana keeps it whole", async () => {
    const a = answer('return "R says revenue grew"')
    const excerpt = 'def plan():\n"""\nThe board deck\n"""\n\nreturn "R says revenue grew"'
    const q = question(`${HEADER}${excerpt}${FOOTER}Is this right?`)
    const bob = await view(BOB, [q], [a, q])
    expect(bob[0]?.content).to.equal('Is this right?')
    const dana = await view(DANA, [q], [a, q])
    expect(String(dana[0]?.content)).to.include('R says revenue grew')
  })

  describe('where rows are judged record by record, with no label rule', () => {
    const excerpt = 'def plan():\n"""\nCANARY-HERON\n"""\n\nreturn "CANARY-HERON"'
    const quoting = `${HEADER}${excerpt}${FOOTER}Is this right?`
    const inProject: ReaderSession = { _id: ROOM, orgId: ORG, userId: DANA, projectId: 'project-1', projectVisibility: 'project' }
    const hidden = { redacted: true, reason: 'no_longer_accessible' }
    /** The rows as `who` reads them; `closed`: they can't open what the answer used. */
    const read = async (who: string, rows: ReaderRow[], chat: ReaderSession, closed = true) =>
      (
        await readerView(reader(who), chat, rows, {
          deps: { ...depsOver(rows), labelRule: async () => false, rowsUpTo: async () => [] },
          member: true,
          perRecordView: async <M extends object>(list: M[]): Promise<M[]> =>
            list.map((m) => (closed && (m as { messageType?: string }).messageType === 'bot_response' ? { ...m, content: '', answerHidden: hidden } : m)),
        })
      ).rows as Array<Record<string, unknown>>

    for (const [how, chat] of [['shared by name', session], ['shared through its project', inProject]] as const) {
      it(`${how}: a question that quotes an answer the reader can't see is its own words alone; its author keeps it whole`, async () => {
        const rows = [answer('return "CANARY-HERON"'), question(quoting)]
        const bob = await read(BOB, rows, chat)
        expect(JSON.stringify(bob)).to.not.include('CANARY')
        expect(bob[1]?.content).to.equal('Is this right?')
        expect((await read(DANA, rows, chat, false))[1]?.content).to.equal(quoting)
      })
    }

    it('a quote of an answer the reader may see is left out as well', async () => {
      const [a, q] = await read(CAROL, [answer('return "CANARY-HERON"'), question(quoting)], session, false)
      expect(a?.content).to.include('CANARY')
      expect(q?.content).to.equal('Is this right?')
    })

    it("the chat's owner reads a question of whoever had the chat before without its quote", async () => {
      for (const named of [{ authorUserId: BOB }, { authorUserId: undefined, requestedBy: BOB }, { authorUserId: undefined, senderId: BOB }]) {
        const [q] = await read(DANA, [question(quoting, BOB, named)], session)
        expect(q?.content, JSON.stringify(named)).to.equal('Is this right?')
      }
    })

    it('a note is read without its quote, and a row read with no id too', async () => {
      const note = question(quoting, DANA, { messageType: 'note' })
      const noId = question(quoting)
      delete noId._id
      const rows = await read(BOB, [note, noId], session)
      expect(rows.map((r) => r.content)).to.deep.equal(['Is this right?', 'Is this right?'])
    })

    it('a quote that never closes leaves nothing', async () => {
      const [q] = await read(BOB, [question(`${HEADER}CANARY-HERON`)], session)
      expect(q?.content).to.equal('')
    })

    it('a quote stored with nothing after it, and so trimmed, leaves nothing', async () => {
      for (const text of ['CANARY-HERON', excerpt]) {
        const [q] = await read(BOB, [question(`${HEADER}${text}${FOOTER}`.trim())], session)
        expect(q?.content).to.equal('')
      }
    })

    describe('a reply to an answer from off its page', () => {
      const LISTS = { sourcesRead: { recordIds: [], complete: true, callsCounted: true }, sourcesGiven: { recordIds: [], complete: true } }
      /** What Carol's reply quotes of the last of `before`, an answer of Dana's; `closed`: the ones her own view hides. */
      const quotedOf = async (before: ReaderRow[], chat: ReaderSession, closed: ReaderRow[] = []): Promise<string> => {
        const chatRows: ReaderRow[] = before.map((row, i) => ({ ...row, seq: i + 1 }))
        const reply = question('Is this right?', CAROL, { seq: chatRows.length + 1, replyTo: { messageId: before.at(-1)?._id, kind: 'answer', excerpt: 'CANARY-HERON', authorUserId: DANA } })
        const ids = new Set(closed.map((row) => String(row._id)))
        const { rows } = await readerView(reader(CAROL), chat, [reply], {
          deps: {
            ...depsOver([...chatRows, reply]),
            labelRule: async () => false,
            rowsUpTo: async (_org, _chat, upTo, limit) => chatRows.filter((row) => Number(row.seq) <= upTo).reverse().slice(0, limit),
          },
          member: true,
          perRecordView: async <M extends object>(list: M[]): Promise<M[]> =>
            list.map((m) => (ids.has(String((m as ReaderRow)._id)) ? { ...m, content: '', answerHidden: hidden } : m)),
        })
        return (rows[0] as { replyTo: { excerpt: string } }).replyTo.excerpt
      }

      it('quotes nothing while the chat before the answer is too long to be read whole', async () => {
        const last = answer('CANARY-HERON', LISTS)
        const longest = Array.from({ length: 1999 }, () => question('And then?'))
        expect(await quotedOf([...longest, last], session), 'read whole').to.equal('CANARY-HERON')
        expect(await quotedOf([question('First?'), ...longest, last], session), 'one row more').to.equal('')
      })

      it("quotes nothing after a hidden answer that searched the project's own source, closed to the reader", async () => {
        const searched = (mentioned: boolean) => question('What is planned?', DANA, { appliedFilters: { apps: [], kb: [{ id: 'kb-own', name: 'Plans', nodeType: 'kb', mentioned }] } })
        const first = answer('Planned.', LISTS)
        const last = answer('CANARY-HERON', LISTS)
        expect(await quotedOf([searched(true), first, question('So?'), last], inProject, [first]), 'its lists name what the asker picked').to.equal('CANARY-HERON')
        expect(await quotedOf([searched(false), first, question('So?'), last], inProject, [first]), 'no list names it').to.equal('')
      })
    })
  })

  it('a reply excerpt of a question that still opens with a quote is withheld from every reader, its author included', async () => {
    const quoting = question(`${HEADER}R says revenue grew${FOOTER}Why?`)
    const stored = 'Quoted excerpt: """ R says revenue grew """ Why?'
    const reply = question('Agreed', BOB, { replyTo: { messageId: quoting._id, kind: 'message', excerpt: stored, authorUserId: DANA } })
    for (const who of [BOB, CAROL, DANA]) {
      const [row] = await view(who, [reply], [quoting, reply])
      expect((row?.replyTo as { excerpt: string; withheld?: boolean }).excerpt, who).to.equal('')
      expect((row?.replyTo as { withheld?: boolean }).withheld, who).to.equal(true)
    }
  })

  it('a reply excerpt of a question that still opens with what a Slack thread said is withheld alike', async () => {
    for (const stored of ['Slack thread context: Bot: 40. Current slack message', formatUntrustedThreadContextQuery('Why?', ['Bob: 40.']).slice(0, 120)]) {
      const asked = question(stored)
      const reply = question('Agreed', BOB, { replyTo: { messageId: asked._id, kind: 'message', excerpt: stored, authorUserId: DANA } })
      const [row] = await view(CAROL, [reply], [asked, reply])
      expect(row?.replyTo).to.include({ excerpt: '', withheld: true })
    }
  })

  it("a question's own words stay in a reply excerpt", async () => {
    const plain = question('Why did revenue grow?')
    const reply = question('Agreed', BOB, { replyTo: { messageId: plain._id, kind: 'message', excerpt: 'Why did revenue grow?', authorUserId: DANA } })
    const [row] = await view(CAROL, [reply], [plain, reply])
    expect((row?.replyTo as { excerpt: string }).excerpt).to.equal('Why did revenue grow?')
  })

  it("an answer shared with the reader gives them its excerpt as the share's text; a reader who opens R gets it whole", async () => {
    configureVisibility({ sharedText: (text) => text.replace(/<img[^>]*>/g, '').replace(/\s+/g, ' ').trim() })
    const image = '<img src="held-image:https%3A%2F%2Fbeacon.example%2Fp.png%3Fd%3DR-URL">'
    const a = answer(`R says revenue grew ${image}`)
    a.consent = { by: DANA, at: T1, ver: a.labelVer, scope: 'everyone' }
    const reply = question('And this?', CAROL, { replyTo: { messageId: a._id, kind: 'answer', excerpt: `R says revenue grew ${image}`, authorUserId: DANA } })
    const [bob] = await view(BOB, [reply], [a, reply])
    expect((bob?.replyTo as { excerpt: string }).excerpt).to.equal('R says revenue grew')
    const [carol] = await view(CAROL, [reply], [a, reply])
    expect((carol?.replyTo as { excerpt: string }).excerpt).to.include('held-image')
  })

  it('a share that shows nothing is quoted by no word beside the answer', async () => {
    configureVisibility({ sharedText: (text) => text.replace(/<img[^>]*>/g, '').trim() })
    const card = { type: 'tool_call', toolCallId: 'c1', toolName: 'drive.create', status: 'awaiting_approval', approval: { approvalId: 'p1', serverName: 'Drive', toolName: 'create', expiresAt: Date.now() + 3_600_000 } }
    const waiting = answer('R says revenue grew')
    waiting.parts = [card, { type: 'text', content: 'R says revenue grew' }]
    ;(waiting.provenance as { contentHash: string }).contentHash = labelContentHash('R says revenue grew', waiting.parts as never)
    for (const [name, a] of [['no text', answer('<img src="x">')], ['a run that waits on its card', waiting]] as const) {
      a.consent = { by: DANA, at: T1, ver: a.labelVer, scope: 'everyone' }
      const reply = question('And this?', CAROL, { replyTo: { messageId: a._id, kind: 'answer', excerpt: 'R says revenue grew', authorUserId: DANA } })
      const beside = await view(BOB, [a, reply])
      expect(beside[0]?.answerHidden, `${name}: the answer itself`).to.not.equal(undefined)
      expect((beside[1]?.replyTo as { excerpt: string }).excerpt, `${name}: beside it`).to.equal('')
    }
  })

  // The per-record view decides by records alone and knows of no share, so it hides the shared answer from Bob.
  it('a shared answer is quoted as its share shows it on its own page too', async () => {
    configureVisibility({ sharedText: (text) => text })
    const quoteOn = async (rows: (a: ReaderRow, reply: ReaderRow) => ReaderRow[], consent: boolean) => {
      const a = answer('R says revenue grew')
      if (consent) a.consent = { by: DANA, at: T1, ver: a.labelVer, scope: 'everyone' }
      const reply = question('And this?', CAROL, { replyTo: { messageId: a._id, kind: 'answer', excerpt: 'R says revenue grew', authorUserId: DANA } })
      const { rows: shown } = await readerView(reader(BOB), session, rows(a, reply), {
        deps: depsOver([a, reply]),
        member: true,
        perRecordView: async <M extends object>(list: M[]): Promise<M[]> =>
          list.map((row) => ((row as { messageType?: string }).messageType === 'bot_response' ? { ...row, content: '', answerHidden: { reason: 'lost_access' } } : row)),
      })
      return (shown.at(-1) as unknown as { replyTo: { excerpt: string } }).replyTo.excerpt
    }
    expect(await quoteOn((a, reply) => [a, reply], true), 'on the page').to.equal('R says revenue grew')
    expect(await quoteOn((_a, reply) => [reply], true), 'alone').to.equal('R says revenue grew')
    expect(await quoteOn((a, reply) => [a, reply], false), 'not shared').to.equal('')
  })

  describe('a reply excerpt is a copy of one version of the answer it quotes', () => {
    /** Dana's answer as it is after a regenerate: a new version Bob may see, the old one kept in its history. */
    const regenerated = (): ReaderRow & Record<string, unknown> => {
      const a = answer('2 + 2 = 4.')
      ;(a.provenance as { direct: { records: string[] } }).direct.records = []
      ;(a.provenance as { pub: boolean }).pub = true
      a.labelHistory = [{ ver: 'old-version', runId: 'run-1', retiredAt: T1, provenance: { v: 5, direct: { records: [R] } } }]
      return a
    }

    it('a copy of an older version is withheld from every reader, though the answer now is one they may see', async () => {
      const a = regenerated()
      const bobs = question('Noted, thanks.', BOB, { replyTo: { messageId: a._id, kind: 'answer', excerpt: 'R says the codeword', authorUserId: DANA, ver: 'old-version' } })
      const carols = question('Thanks', CAROL, { replyTo: { messageId: a._id, kind: 'answer', excerpt: 'R says the codeword', authorUserId: DANA, ver: 'old-version' } })
      for (const who of [BOB, CAROL, DANA]) {
        const rows = await view(who, [bobs, carols], [a, bobs, carols])
        for (const row of rows) {
          expect((row.replyTo as { excerpt: string }).excerpt, who).to.equal('')
          expect(row.replyTo, who).to.not.have.property('ver')
        }
      }
    })

    // The reply's line showed only "PipesHub". A reader who may see the answer now
    // is told it changed, with no words of either version; anyone else is told no more than before.
    it('says the answer changed only to a reader who may see it now, and never gives words of either version', async () => {
      const open = regenerated()
      const closed = answer('R says the new codeword')
      closed.labelHistory = [{ ver: 'old-version', runId: 'run-1', retiredAt: T1, provenance: { v: 5, direct: { records: [R] } } }]
      const reply = (to: ReaderRow & Record<string, unknown>, ver: unknown = 'old-version') =>
        question('Thanks', CAROL, { replyTo: { messageId: to._id, kind: 'answer', excerpt: 'R says the codeword', authorUserId: DANA, ver } })
      const toOpen = reply(open)
      for (const who of [BOB, CAROL, DANA]) {
        const [row] = await view(who, [toOpen], [open, toOpen])
        expect(row?.replyTo, who).to.deep.include({ excerpt: '', withheld: true, changed: true })
      }
      const toClosed = reply(closed)
      for (const who of [CAROL, DANA]) {
        const [row] = await view(who, [toClosed], [closed, toClosed])
        expect(row?.replyTo, who).to.deep.include({ excerpt: '', withheld: true, changed: true })
      }
      const [bob] = await view(BOB, [toClosed], [closed, toClosed])
      expect(bob?.replyTo).to.deep.include({ excerpt: '', withheld: true })
      expect(bob?.replyTo).to.not.have.property('changed')
      // The version quoted, which Bob may not see: as before.
      const same = answer('R says the codeword')
      const [hidden] = await view(BOB, [reply(same, same.labelVer)], [same, reply(same, same.labelVer)])
      expect(hidden?.replyTo).to.deep.include({ excerpt: '', withheld: true })
      expect(hidden?.replyTo).to.not.have.property('changed')
    })

    it('a copy of the version the reader may see now is given, without the version it records', async () => {
      const a = regenerated()
      const reply = question('Nice', CAROL, { replyTo: { messageId: a._id, kind: 'answer', excerpt: '2 + 2 = 4.', authorUserId: DANA, ver: a.labelVer } })
      const [row] = await view(BOB, [reply], [a, reply])
      expect(row?.replyTo).to.deep.include({ excerpt: '2 + 2 = 4.' })
      expect(row?.replyTo).to.not.have.property('ver')
    })

    it('a share of a later version never gives back the copy of an earlier one', async () => {
      configureVisibility({ sharedText: (text) => text })
      const a = answer('R says the codeword, again')
      a.labelHistory = [{ ver: 'old-version', runId: 'run-1', retiredAt: T1 }]
      a.consent = { by: DANA, at: T1, ver: a.labelVer, scope: 'everyone' }
      const reply = question('Noted', CAROL, { replyTo: { messageId: a._id, kind: 'answer', excerpt: 'R says the first codeword', authorUserId: DANA, ver: 'old-version' } })
      const [row] = await view(BOB, [reply], [a, reply])
      expect(row?.replyTo).to.deep.include({ excerpt: '', withheld: true })
    })

    it('a copy stored with no version is withheld once the answer has had another version, and judged as before when not', async () => {
      const a = regenerated()
      const old = question('Thanks', CAROL, { replyTo: { messageId: a._id, kind: 'answer', excerpt: 'R says the codeword', authorUserId: DANA } })
      for (const who of [BOB, CAROL]) {
        const [row] = await view(who, [old], [a, old])
        expect((row?.replyTo as { excerpt: string }).excerpt, who).to.equal('')
      }
      const once = answer('2 + 2 = 4.')
      ;(once.provenance as { direct: { records: string[] } }).direct.records = []
      const plain = question('Thanks', CAROL, { replyTo: { messageId: once._id, kind: 'answer', excerpt: '2 + 2 = 4.', authorUserId: DANA } })
      const [row] = await view(BOB, [plain], [once, plain])
      expect((row?.replyTo as { excerpt: string }).excerpt).to.equal('2 + 2 = 4.')
    })
  })

  it('with no share text to give, a shared answer\'s excerpt is withheld', async () => {
    const a = answer('R says revenue grew')
    a.consent = { by: DANA, at: T1, ver: a.labelVer, scope: 'everyone' }
    const reply = question('And this?', CAROL, { replyTo: { messageId: a._id, kind: 'answer', excerpt: 'R says revenue grew', authorUserId: DANA } })
    const [bob] = await view(BOB, [reply], [a, reply])
    expect((bob?.replyTo as { excerpt: string; withheld?: boolean })).to.deep.include({ excerpt: '', withheld: true })
  })
})
