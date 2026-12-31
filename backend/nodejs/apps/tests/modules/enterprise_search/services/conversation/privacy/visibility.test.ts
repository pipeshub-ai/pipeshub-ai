import { expect } from 'chai'
import {
  configureVisibility,
  consentCovers,
  everyMemberOf,
  fullOK,
  hiddenRowFor,
  hiddenView,
  consentedView,
  includableRows,
  memberSinceOf,
  pubVersion,
  readerView,
  resetVisibility,
  sealedRef,
  unlabelledAnswers,
  visibleRows,
  waitsForApproval,
  whyNotWidenable,
  widenOK,
  withoutSteps,
  type Reader,
  type ReaderRow,
  type ReaderSession,
  type VisibilityDeps,
} from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { asOfItsOwner } from '../../../../../../src/libs/repositories/conversation/chat-files'
import { NOBODY } from '../../../../../../src/libs/repositories/conversation/hand-overs/turn-writer'
import { VerdictStore } from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/verdict-store'
import { labelContentHash } from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/label'
import { formatPreviousConversations } from '../../../../../../src/modules/enterprise_search/utils/utils'
import type { EpochSource } from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/epochs'
import { newReadable, type Readable } from '../../../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { setConversationRepository } from '../../../../../../src/libs/repositories/conversation'
import { settlesAt } from '../../../../../helpers/settles-at'
import { NO_RECORD_OPTIONS } from '../../../../../../src/libs/utils/card-options-access'
import { answersWithoutLabels } from '../../../helpers/unlabelled-store'

const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const ROOM = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const DANA = 'd00000000000000000000001'
const CAROL = 'c00000000000000000000002'
const BOB = 'b00000000000000000000003'
const IVY = 'e00000000000000000000004'
const PRIYA = 'f00000000000000000000005'
const ZED = '900000000000000000000006'

const R = 'rec-R'
const R2 = 'rec-R2'

/** Who can open what, as the access service answers. */
const OPENS: Record<string, string[]> = {
  [DANA]: [R, R2],
  [CAROL]: [R, R2],
  [IVY]: [R],
  [BOB]: [],
  [PRIYA]: [],
  [ZED]: [],
}

const T0 = new Date('2026-10-01T10:00:00Z')
const T1 = new Date('2026-10-02T10:00:00Z')
const T2 = new Date('2026-10-03T10:00:00Z')

const session: ReaderSession = {
  _id: ROOM,
  orgId: ORG,
  userId: DANA,
  sharedWith: [
    { userId: CAROL, accessLevel: 'write', addedAt: T0 },
    { userId: BOB, accessLevel: 'write', addedAt: T0 },
    { userId: IVY, accessLevel: 'read', addedAt: T0 },
    { userId: PRIYA, accessLevel: 'write', addedAt: T2 },
  ],
}

const reader = (userId: string): Reader => ({ userId, orgId: ORG })

const label = (over: Record<string, unknown> = {}, ver = '', hash = ''): Record<string, unknown> => ({
  v: 5,
  ver,
  contentHash: hash,
  direct: {
    records: [],
    vrids: [],
    nodes: [],
    saVrids: [],
    personal: [],
    agents: [],
    chat: [],
    projects: [],
    marks: [],
    ...((over.direct as object | undefined) ?? {}),
  },
  parents: [],
  complete: true,
  tagset: 1,
  pub: false,
  ...Object.fromEntries(Object.entries(over).filter(([k]) => k !== 'direct')),
})

let n = 0
const nextId = (): string => (++n).toString(16).padStart(24, '0')

/** An answer row stored the way the save seals it: its label bound to its version and to the hash of its text. */
const answer = (
  content: string,
  over: Record<string, unknown> = {},
  labelOver: Record<string, unknown> | null = {},
  requestedBy = DANA,
): ReaderRow & Record<string, unknown> => {
  const labelVer = (over.labelVer as string | undefined) ?? nextId()
  const parts = (over.parts as unknown[] | undefined) ?? [{ type: 'text', content }]
  const row: ReaderRow & Record<string, unknown> = {
    _id: nextId(),
    sessionId: ROOM,
    orgId: ORG,
    messageType: 'bot_response',
    requestedBy,
    content,
    parts,
    labelVer,
    createdAt: T1,
    ...over,
  }
  if (labelOver !== null) {
    row.provenance = label(labelOver, labelVer, labelContentHash(content, parts))
  }
  return row
}

const question = (content: string, authorUserId = DANA): ReaderRow & Record<string, unknown> => ({
  _id: nextId(),
  sessionId: ROOM,
  messageType: 'user_query',
  authorUserId,
  content,
  createdAt: T1,
})

interface World {
  deps: Partial<VisibilityDeps>
  asked: Array<{ userId: string; ids: string[] }>
  runsAsked: Array<{ sessionIds: string[]; runIds: string[] }>
  store: Map<string, ReaderRow>
  /** Each chat's stored audience epoch, which a share or its end moves on. */
  audience: Map<string, number>
  /** The ids of each read of the label store, in order. */
  labelReads: string[][]
}

/** A fake access service and label store over `rows`. */
const world = (
  rows: ReaderRow[],
  opts: { fail?: boolean; deleted?: string[]; agents?: Record<string, string[]>; service?: string[]; epochs?: EpochSource } = {},
): World => {
  const store = new Map<string, ReaderRow>(rows.map((r) => [String(r._id), r]))
  const asked: World['asked'] = []
  const runsAsked: World['runsAsked'] = []
  const audience = new Map<string, number>()
  const labelReads: string[][] = []
  const deps: Partial<VisibilityDeps> & Record<string, unknown> = {
    readable: async (who, ids) => {
      asked.push({ userId: who.userId, ids: [...ids] })
      if (opts.fail) {
        return { readable: new Set(), asked: new Set(), deleted: new Set(), failed: true, validUntil: Date.now() + 5000 }
      }
      const opens = new Set(OPENS[who.userId] ?? [])
      for (const d of opts.deleted ?? []) opens.delete(d)
      return {
        readable: new Set(ids.filter((id) => opens.has(id))),
        asked: new Set(ids),
        deleted: new Set(ids.filter((id) => (opts.deleted ?? []).includes(id))),
        failed: false,
        validUntil: Date.now() + 30_000,
      }
    },
    labels: async (_org, ids) => {
      labelReads.push([...ids])
      return new Map(ids.flatMap((id) => (store.has(id) ? [[id, store.get(id) as ReaderRow]] : [])))
    },
    audiences: async (_org: string, ids: readonly string[]) => new Map(ids.map((id) => [id, audience.get(id) ?? 0])),
    runs: async (_org, sessionIds, runIds) => {
      runsAsked.push({ sessionIds: [...sessionIds], runIds: [...runIds] })
      const wrote = (row: ReaderRow): boolean =>
        runIds.includes(row.runId as string) ||
        (Array.isArray(row.labelHistory) && row.labelHistory.some((e) => runIds.includes((e as { runId?: string }).runId as string))) ||
        (Array.isArray(row.parts) && row.parts.some((p) => runIds.includes((p as { runId?: string }).runId as string)))
      return [...store.values()].filter((row) => sessionIds.includes(String(row.sessionId)) && wrote(row))
    },
    canUseAgent: async (who, key) => (opts.agents?.[key] ?? []).includes(who.userId),
    canReadConversation: async () => undefined,
    canReadProject: async () => undefined,
    isServiceAgent: async (_org, key) => (opts.service ?? []).includes(key),
    sharedText: (text) => text.replace(/\[[^\]]*\]\([^)]*\)/g, ''),
    // When this build first served (the boot stamp's record): after Bob and the others joined, before Priya did.
    switchAt: async () => T1.getTime(),
    labelRule: async () => true,
    store: new VerdictStore(),
    ...(opts.epochs && { epochs: opts.epochs }),
  }
  return { deps, asked, runsAsked, store, audience, labelReads }
}

const verdictsFor = async (who: string, rows: ReaderRow[], w: World, extra: Record<string, unknown> = {}) =>
  visibleRows(reader(who), session, rows, { deps: w.deps, member: true, ...extra })

describe('the reader check: who may see an answer', () => {
  beforeEach(() => {
    // No answer here keeps a label of what its run read, which the per-record view asks for.
    setConversationRepository({ listLabelledAnswers: answersWithoutLabels, listMessageLabels: async () => new Map(), listRedactedRecordIds: async () => [] } as never)
  })
  afterEach(() => {
    setConversationRepository()
    resetVisibility()
  })

  describe('an answer is shown only to readers who can open everything its label names', () => {
    it("Dana's answer that read R: Dana and Carol see it, Bob and Priya do not", async () => {
      const a = answer('R says revenue grew 12%.', {}, { direct: { records: [R] } })
      const w = world([a])
      for (const [who, expected] of [
        [DANA, 'visible'],
        [CAROL, 'visible'],
        [BOB, 'hidden'],
        [PRIYA, 'hidden'],
      ] as const) {
        const v = (await verdictsFor(who, [a], w)).get(String(a._id))
        expect(v?.verdict, who).to.equal(expected)
        if (expected === 'hidden') expect(v?.reason).to.equal('sources')
      }
    })

    it('partial access is not enough: Ivy can open R but not R2', async () => {
      const a = answer('R and R2.', {}, { direct: { records: [R], nodes: [R2] } })
      const w = world([a])
      expect((await verdictsFor(IVY, [a], w)).get(String(a._id))?.verdict).to.equal('hidden')
      expect((await verdictsFor(CAROL, [a], w)).get(String(a._id))?.verdict).to.equal('visible')
    })

    it("an answer that used the asker's own tool is hers alone, even for Carol who can open everything else", async () => {
      const a = answer('From your tracker.', {}, { direct: { records: [R], personal: [DANA] } })
      const w = world([a])
      expect((await verdictsFor(DANA, [a], w)).get(String(a._id))?.verdict).to.equal('visible')
      const carol = (await verdictsFor(CAROL, [a], w)).get(String(a._id))
      expect(carol).to.include({ verdict: 'hidden', reason: 'personal' })
    })

    it('an answer that names nothing is shown to every member', async () => {
      const a = answer('Hello.', {}, { pub: true })
      const w = world([a])
      expect((await verdictsFor(BOB, [a], w)).get(String(a._id))?.verdict).to.equal('visible')
    })
  })

  describe('a label that cannot be relied on leaves the answer to its asker', () => {
    const cases: Array<[string, () => ReaderRow, string]> = [
      ['no label', () => answer('No label.', {}, null), 'label_missing'],
      ['an incomplete label', () => answer('Partly labelled.', {}, { complete: false, incomplete: ['untagged_prompt_part:tool'] }), 'label_incomplete'],
      ['a label of an unknown version', () => answer('Future.', {}, { v: 6 }), 'label_unknown_version'],
      ['a label with an unknown kind of source', () => answer('Future.', {}, { direct: { future: [] } }), 'label_unknown_version'],
      [
        'text changed behind its label',
        () => {
          const a = answer('Original.', {}, {})
          return { ...a, content: 'Changed by a write that bypassed the save.' }
        },
        'label_stale',
      ],
    ]
    for (const [what, make, reason] of cases) {
      it(`${what}: the asker sees it, Carol does not (${reason})`, async () => {
        // What is stored: the check reads the label and the text it is bound to from the store.
        const a = make()
        const w = world([a])
        expect((await verdictsFor(DANA, [a], w)).get(String(a._id))?.verdict).to.equal('visible')
        expect((await verdictsFor(CAROL, [a], w)).get(String(a._id))).to.include({ verdict: 'hidden', reason })
      })
    }

    it('the stored label is the one judged, never one a caller passes in', async () => {
      const stored = answer('R says.', {}, { direct: { records: [R] } })
      const w = world([stored])
      const forged = { ...stored, provenance: label({ pub: true }, String(stored.labelVer), labelContentHash(String(stored.content), stored.parts)) }
      expect((await verdictsFor(BOB, [forged], w)).get(String(stored._id))?.verdict).to.equal('hidden')
    })
  })

  describe('with strict labels off (group chats off), another person\'s answer is left to the per-record view', () => {
    // The per-record view as before labels: an answer is shown while the reader can open every record it cited.
    const byCited = (who: string) => async <M extends object>(rows: M[]): Promise<M[]> =>
      rows.map((m) => {
        const cited = ((m as { cited?: string[] }).cited ?? [])
        return cited.every((id) => (OPENS[who] ?? []).includes(id))
          ? m
          : ({ ...m, answerHidden: { redacted: true, reason: 'no_access' } } as M)
      })
    const viewOf = async (who: string, row: ReaderRow, strict: boolean) => {
      const w = world([row])
      w.deps.strictLabels = async () => strict
      const view = await readerView(reader(who), session, [row], {
        deps: w.deps, member: true, perRecordView: byCited(who), perRecordFor: unlabelledAnswers,
      })
      return { row: view.rows[0] as Record<string, unknown>, verdict: view.verdicts.get(String(row._id)) }
    }
    const cases: Array<[string, () => ReaderRow & Record<string, unknown>]> = [
      ['no label', () => answer('R says revenue grew.', { cited: [R] }, null)],
      ['an incomplete label', () => answer('R says revenue grew.', { cited: [R] }, { complete: false, incomplete: ['harness_label_incomplete'] })],
    ]
    for (const [what, make] of cases) {
      it(`${what}: Carol, who can open R, sees it; Bob, who cannot, does not`, async () => {
        const carol = await viewOf(CAROL, make(), false)
        expect(carol.row.content).to.equal('R says revenue grew.')
        expect(carol.verdict).to.include({ verdict: 'visible', basis: 'before_labels' })
        const bob = await viewOf(BOB, make(), false)
        expect(bob.row.answerHidden).to.deep.include({ redacted: true })
        expect(bob.row.content).to.not.equal('R says revenue grew.')
      })

      it(`${what}: with strict labels on (group chats on), Carol still does not see it`, async () => {
        const carol = await viewOf(CAROL, make(), true)
        expect(carol.verdict).to.include({ verdict: 'hidden' })
        expect(carol.row.content).to.not.equal('R says revenue grew.')
      })
    }

    // A whole-chat share made after the answers, read only: Bob, who opens nothing, joined after they were written.
    const sharedLater: ReaderSession = { _id: ROOM, orgId: ORG, userId: DANA, sharedWith: [{ userId: BOB, accessLevel: 'read', addedAt: T2 }] }
    const chatView = async (rows: Array<ReaderRow & Record<string, unknown>>, strict: boolean) => {
      const w = world(rows)
      w.deps.strictLabels = async () => strict
      const view = await readerView(reader(BOB), sharedLater, rows, {
        deps: w.deps, member: true, perRecordView: byCited(BOB), perRecordFor: unlabelledAnswers,
      })
      return rows.map((row, i) => ({
        content: (view.rows[i] as Record<string, unknown>).content,
        hidden: (view.rows[i] as Record<string, unknown>).answerHidden,
        verdict: view.verdicts.get(String(row._id)),
      }))
    }
    // Every answer of an owner whose runs are all stamped with their own personal mark (a skill of theirs in the
    // catalogue): one on a record Bob can't open, a file, the web, and "144".
    const markedOwner = () => [
      answer('R says revenue grew.', { cited: [R] }, { direct: { records: [R], personal: [DANA] } }),
      answer('The code word is kestrel.', {}, { direct: { personal: [DANA] } }),
      answer('About 390,000 people.', {}, { direct: { personal: [DANA] } }),
      answer('144', {}, { direct: { personal: [DANA] } }),
    ]
    // A record answer first, then three that were given it whole.
    const builtOnRecord = () => {
      const first = answer('R says revenue grew.', { cited: [R] }, { direct: { records: [R] } })
      const on = { parents: [{ id: first._id, ver: first.labelVer, mode: 'full' }] }
      return [first, answer('The code word is kestrel.', {}, on), answer('5,895 metres.', {}, on), answer('169', {}, on)]
    }

    it("a complete label naming Dana's personal mark: Bob reads her answers that cite nothing he can't open", async () => {
      const rows = markedOwner()
      const seen = await chatView(rows, false)
      for (const i of [1, 2, 3]) {
        expect(seen[i]?.content).to.equal(rows[i]?.content)
        expect(seen[i]?.verdict).to.include({ verdict: 'visible', basis: 'before_labels' })
      }
      // The answer on R is still the per-record view's: Bob can't open R, so its words never reach him.
      expect(seen[0]?.hidden).to.deep.include({ redacted: true })
      expect(seen[0]?.content).to.not.equal('R says revenue grew.')
    })

    // The stand-in judges by citations alone; the real view also judges by what an answer was given (viewer-redaction tests).
    it('answers given an earlier record answer are left to the per-record view; the record answer stays hidden', async () => {
      const rows = builtOnRecord()
      const seen = await chatView(rows, false)
      for (const i of [1, 2, 3]) {
        expect(seen[i]?.content).to.equal(rows[i]?.content)
        expect(seen[i]?.verdict).to.include({ verdict: 'visible', basis: 'before_labels' })
      }
      expect(seen[0]?.hidden).to.deep.include({ redacted: true })
      expect(seen[0]?.content).to.not.equal('R says revenue grew.')
    })

    it('with strict labels on (group chats on), both chats read as the labels say: nothing of them reaches Bob', async () => {
      const marked = await chatView(markedOwner(), true)
      for (const seen of marked) expect(seen.verdict).to.include({ verdict: 'hidden', reason: 'personal' })
      const built = await chatView(builtOnRecord(), true)
      expect(built[0]?.verdict).to.include({ verdict: 'hidden', reason: 'sources' })
      for (const seen of built.slice(1)) expect(seen.verdict).to.include({ verdict: 'hidden', reason: 'parent' })
      for (const seen of [...marked, ...built]) expect(['R says revenue grew.', '144', '169']).to.not.include(seen.content)
    })

    it("an incomplete label naming Dana's personal sign-in goes to the per-record view too", async () => {
      const a = answer('From your tracker.', { cited: [R] }, { complete: false, incomplete: ['harness_label_incomplete'], direct: { personal: [DANA] } })
      const carol = await viewOf(CAROL, a, false)
      expect(carol.verdict).to.include({ verdict: 'visible', basis: 'before_labels' })
      const bob = await viewOf(BOB, a, false)
      expect(bob.row.content).to.not.equal('From your tracker.')
    })

    for (const threadText of ['own', 'after'] as const)
      it(`an answer given from a thread stays with who asked, whichever way the page judges it (${threadText})`, async () => {
        const rows = [
          answer('From the thread.', { threadText }, {}),
          answer('From the thread.', { threadText }, { complete: false, incomplete: ['harness_label_incomplete'] }),
          answer('From the thread.', { threadText }, null),
        ]
        for (const row of rows)
          for (const strict of [false, true]) {
            const carol = await viewOf(CAROL, row, strict)
            expect(carol.verdict).to.include({ verdict: 'hidden', reason: 'label_incomplete' })
            expect(JSON.stringify(carol.row)).to.not.include('From the thread.')
            const dana = await viewOf(DANA, row, strict)
            expect(dana.row.content).to.equal('From the thread.')
            // Nor is it given to another person's model.
            const w = world([row])
            w.deps.strictLabels = async () => strict
            const given = await includableRows(reader(CAROL), session, [row], { deps: w.deps })
            expect(JSON.stringify(given)).to.not.include('From the thread.')
          }
      })

    it('a check of one version goes by what is stored of the answer, not by the row it is given', async () => {
      const plain = answer('From the thread.', {}, {})
      for (const threadText of ['own', 'after', undefined] as const) {
        const w = world([{ ...plain, threadText }])
        expect(await fullOK(reader(CAROL), plain, String(plain.labelVer), { deps: w.deps, session }), String(threadText)).to.equal(threadText === undefined)
        expect(await fullOK(reader(DANA), plain, String(plain.labelVer), { deps: w.deps, session })).to.equal(true)
      }
    })

    it('an answer given from a thread that who asked shared is shown to whom they shared it with', async () => {
      const made = answer('From the thread.', { threadText: 'own' }, {})
      const shared = { ...made, consent: { by: DANA, at: T1, ver: made.labelVer, scope: 'everyone' } }
      configureVisibility({ sharedText: world([]).deps.sharedText })
      for (const strict of [false, true]) {
        const carol = await viewOf(CAROL, shared, strict)
        expect(carol.verdict).to.include({ verdict: 'consented' })
        expect(carol.row).to.include({ content: 'From the thread.', sharedWithYou: true })
      }
    })

    it('while what a row came with cannot be read, only who asked is shown it', async () => {
      const row = answer('R says revenue grew.', { cited: [R] }, {})
      const w = world([row])
      w.deps.strictLabels = async () => false
      w.deps.labels = async () => {
        throw new Error('no read')
      }
      const seen = async (who: string) =>
        (await readerView(reader(who), session, [row], { deps: w.deps, member: true, perRecordView: byCited(who), perRecordFor: unlabelledAnswers }))
      expect((await seen(CAROL)).verdicts.get(String(row._id))?.verdict).to.equal('unchecked')
      expect(((await seen(DANA)).rows[0] as { content?: string }).content).to.equal('R says revenue grew.')
    })

    it('an answer the read of the labels leaves out is judged as one that cannot be read', async () => {
      const [gone, there] = [answer('R says revenue grew.', { cited: [R] }, {}), answer('R says costs fell.', { cited: [R] }, {})]
      const w = world([there])
      w.deps.strictLabels = async () => false
      const seen = async (who: string) =>
        (await readerView(reader(who), session, [gone, there], { deps: w.deps, member: true, perRecordView: byCited(who), perRecordFor: unlabelledAnswers }))
      const carol = await seen(CAROL)
      expect(carol.verdicts.get(String(gone._id))?.verdict).to.equal('unchecked')
      expect(JSON.stringify(carol.rows)).to.not.include('revenue grew')
      expect((carol.rows[1] as { content?: string }).content).to.equal('R says costs fell.')
      expect(((await seen(DANA)).rows[0] as { content?: string }).content).to.equal('R says revenue grew.')
    })

    it('a stale label (text changed behind it) still hides it', async () => {
      const a = answer('Original.', { cited: [R] }, {})
      const carol = await viewOf(CAROL, { ...a, content: 'Changed by a write that bypassed the save.' }, false)
      expect(carol.verdict).to.include({ verdict: 'hidden', reason: 'label_stale' })
    })

    it("Carol's model is not given it: what a turn's model reads keeps the strict rule", async () => {
      const a = answer('R says revenue grew.', { cited: [R] }, null)
      const w = world([a])
      w.deps.strictLabels = async () => false
      const rows = (await includableRows(reader(CAROL), session, [a], { deps: w.deps })) as Array<Record<string, unknown>>
      expect(rows[0]).to.include({ content: '' })
    })
  })

  describe('every failed check hides', () => {
    it("a check that cannot answer hides Dana's answer from Carol as unchecked; Dana keeps her own, as the per-record view shows it", async () => {
      const a = answer('R says.', {}, { direct: { records: [R] } })
      const w = world([a], { fail: true })
      expect((await verdictsFor(CAROL, [a], w)).get(String(a._id))).to.include({ verdict: 'unchecked', reason: 'check_failed' })
      expect((await verdictsFor(DANA, [a], w)).get(String(a._id))).to.include({ verdict: 'visible', basis: 'asker' })
    })

    describe("the asker keeps her own answers while the check can't run (as the per-record view shows them)", () => {
      const solo: ReaderSession = { _id: 'eeeeeeeeeeeeeeeeeeeeeeee', orgId: ORG, userId: DANA }
      const agentChat: ReaderSession = { _id: 'ffffffffffffffffffffffff', orgId: ORG, userId: DANA, agentKey: 'agent-1' }
      const perRecordView = async <M extends object>(rows: M[]): Promise<M[]> => rows

      it('in a solo chat, an agent chat and a room: shown to Dana, the note for everyone else', async () => {
        for (const [where, chat] of [['solo', solo], ['agent chat', agentChat], ['room', session]] as const) {
          const a = answer('Dana: R says revenue grew.', { sessionId: chat._id }, { direct: { records: [R], nodes: ['kb-dana'] } })
          const w = world([a], { fail: true })
          const dana = await readerView(reader(DANA), chat, [a], { deps: w.deps, member: true, perRecordView })
          expect((dana.rows[0] as { content: string }).content, where).to.equal('Dana: R says revenue grew.')
          expect(dana.verdicts.get(String(a._id)), where).to.include({ verdict: 'visible', basis: 'asker' })
        }
        const a = answer('Dana: R says revenue grew.', {}, { direct: { records: [R] } })
        const w = world([a], { fail: true })
        const carol = await readerView(reader(CAROL), session, [a], { deps: w.deps, member: true, perRecordView })
        expect((carol.rows[0] as { content: string }).content).to.equal("We couldn't check your access to the sources this answer used, so it's hidden for now. Try again in a moment.")
      })

      it('an agent the check cannot settle is the asker\'s still; a check that ran and found her access gone leaves her own to the per-record view, as on main', async () => {
        const agentAnswer = answer('Via the agent.', {}, { direct: { agents: [{ key: 'agent-1', kind: 'config' }] } })
        const w = world([agentAnswer])
        w.deps.canUseAgent = async () => undefined
        expect((await verdictsFor(DANA, [agentAnswer], w)).get(String(agentAnswer._id))).to.include({ verdict: 'visible', basis: 'asker' })
        expect((await verdictsFor(CAROL, [agentAnswer], w)).get(String(agentAnswer._id))?.verdict).to.equal('unchecked')
        const lost = answer('R3 says.', {}, { direct: { records: ['rec-R3'] } })
        const w2 = world([lost])
        expect((await verdictsFor(DANA, [lost], w2)).get(String(lost._id))).to.include({ verdict: 'visible', basis: 'asker' })
        expect((await verdictsFor(CAROL, [lost], w2)).get(String(lost._id))).to.include({ verdict: 'hidden', reason: 'sources' })
      })

      it('a denial settled beside what could not be checked hides it from others; her own goes to the per-record view', async () => {
        const a = answer('R and R3.', {}, { direct: { records: [R, 'rec-R3'] } })
        const w = world([a])
        w.deps.readable = async (_who, ids) => ({ readable: new Set(), asked: new Set(ids.filter((id) => id === 'rec-R3')), deleted: new Set(), failed: true, validUntil: Date.now() + 5000 })
        expect((await verdictsFor(DANA, [a], w)).get(String(a._id))).to.include({ verdict: 'visible', basis: 'asker' })
        expect((await verdictsFor(CAROL, [a], w)).get(String(a._id))).to.include({ verdict: 'hidden', reason: 'sources' })
      })

      it("her own answer still goes through the per-record view, which decides as it did before labels", async () => {
        const a = answer('Dana: R says.', {}, { direct: { records: [R] } })
        const w = world([a], { fail: true })
        const seen: unknown[] = []
        const marking = async <M extends object>(rows: M[]): Promise<M[]> => {
          seen.push(...rows)
          return rows.map((r) => ({ ...r, answerHidden: { redacted: true, reason: 'access_check_unavailable' } }) as M)
        }
        const dana = await readerView(reader(DANA), session, [a], { deps: w.deps, member: true, perRecordView: marking, perRecordFor: unlabelledAnswers })
        expect(seen).to.have.length(1)
        expect((dana.rows[0] as { content: string }).content).to.equal("We couldn't check your access to the sources this answer used, so it's hidden for now. Try again in a moment.")
      })

      it("her model is given none of her own answer while the check can't run, as her own view hides it then", async () => {
        const a = answer('Dana: R says.', {}, { direct: { records: [R] } })
        const w = world([a], { fail: true })
        const rows = (await includableRows(reader(DANA), session, [a], { deps: w.deps })) as Array<Record<string, unknown>>
        expect(rows[0]).to.include({ content: '' })
        expect(rows[0]).to.not.have.property('_ref')
      })
    })

    it('except the run that just answered, for its own asker: retrieval checked it', async () => {
      const a = answer('R says.', {}, { direct: { records: [R] } })
      const w = world([a], { fail: true })
      const v = await visibleRows(reader(DANA), session, [a], { deps: w.deps, member: true, freshIds: [a._id] })
      expect(v.get(String(a._id))?.verdict).to.equal('visible')
      const carol = await visibleRows(reader(CAROL), session, [a], { deps: w.deps, member: true, freshIds: [a._id] })
      expect(carol.get(String(a._id))?.verdict).to.equal('unchecked')
    })

    it('an access service that throws hides', async () => {
      const a = answer('R says.', {}, { direct: { records: [R] } })
      const w = world([a])
      w.deps.readable = () => Promise.reject(new Error('down'))
      expect((await verdictsFor(CAROL, [a], w)).get(String(a._id))?.verdict).to.equal('unchecked')
    })

    it('a label store that cannot be read leaves every answer to its asker', async () => {
      const a = answer('R says.', { sourcesRead: null }, { direct: { records: [R] } })
      const w = world([a])
      w.deps.labels = () => Promise.reject(new Error('down'))
      expect((await verdictsFor(CAROL, [a], w)).get(String(a._id))).to.include({ verdict: 'hidden', reason: 'label_missing' })
      expect((await verdictsFor(DANA, [a], w)).get(String(a._id))?.verdict).to.equal('visible')
    })

    it("a label store that cannot be read, for a row that doesn't say what its run read: it can't be checked, for its asker too", async () => {
      const a = answer('R says.', {}, { direct: { records: [R] } })
      expect(a).to.not.have.any.keys('sourcesRead', 'sourcesGiven')
      const w = world([a])
      w.deps.labels = () => Promise.reject(new Error('down'))
      expect((await verdictsFor(DANA, [a], w)).get(String(a._id))?.verdict).to.equal('unchecked')
      expect((await verdictsFor(CAROL, [a], w)).get(String(a._id))?.verdict).to.equal('hidden')
    })

    it('an agent nobody can check hides the answer', async () => {
      const a = answer('Agent answer.', {}, { direct: { agents: [{ key: 'agent-1', kind: 'config' }] } })
      const w = world([a])
      w.deps.canUseAgent = async () => undefined
      expect((await verdictsFor(CAROL, [a], w)).get(String(a._id))?.verdict).to.equal('unchecked')
    })
  })

  describe('a deleted source', () => {
    it('its asker is not let past it by the label: their per-record view decides, as for a source they lost; nobody else reads it', async () => {
      const a = answer('R says.', {}, { direct: { records: [R] } })
      const w = world([a], { deleted: [R] })
      expect((await verdictsFor(DANA, [a], w)).get(String(a._id))).to.include({ verdict: 'visible', basis: 'asker' })
      expect((await verdictsFor(CAROL, [a], w)).get(String(a._id))).to.include({ verdict: 'hidden', reason: 'deleted' })
    })

    it('counts the same behind a follow-up of the asker', async () => {
      const a = answer('R says.', {}, { direct: { records: [R] } })
      const t = answer('As I said.', {}, { parents: [{ id: a._id, ver: a.labelVer, mode: 'text' }] })
      const w = world([a, t], { deleted: [R] })
      expect((await verdictsFor(DANA, [t], w)).get(String(t._id))).to.include({ verdict: 'visible', basis: 'asker' })
    })

    it("in a chat handed over, an answer that names no one is its earlier owner's: the owner is nobody else's asker", async () => {
      const chat = { ownerId: DANA, handedOver: [{ from: CAROL, seq: 2 }] }
      const at = (seq: number) => {
        const row: ReaderRow = { ...answer('R says.', { seq }, { direct: { records: [R] } }) }
        delete row.requestedBy
        return asOfItsOwner(row, chat)
      }
      const before = at(2)
      const since = at(4)
      const w = world([before, since], { deleted: [R] })
      const verdicts = await verdictsFor(DANA, [before, since], w)
      expect(verdicts.get(String(before._id))).to.include({ verdict: 'hidden', reason: 'deleted' })
      expect(verdicts.get(String(since._id))?.verdict).to.equal('visible')
    })
  })

  describe('earlier answers an answer was given', () => {
    it("Dana's follow-up built on her answer that read R is hidden from Bob, though it names nothing itself", async () => {
      const a1 = answer('R says.', {}, { direct: { records: [R] } })
      const t1 = answer('As I said.', {}, { parents: [{ id: a1._id, ver: a1.labelVer, mode: 'text' }] })
      const w = world([a1, t1])
      expect((await verdictsFor(BOB, [t1], w)).get(String(t1._id))).to.include({ verdict: 'hidden', reason: 'parent' })
      expect((await verdictsFor(CAROL, [t1], w)).get(String(t1._id))?.verdict).to.equal('visible')
    })

    it('a parent is judged at the version the child was given: a later regenerate does not change it', async () => {
      const v0 = nextId()
      const oldLabel = label({ direct: { records: [R] } }, v0, 'old-hash')
      const a1 = answer('Now from the handbook.', { labelHistory: [{ ver: v0, provenance: oldLabel, steps: [] }] }, { pub: true })
      const t1 = answer('Built on the old one.', {}, { parents: [{ id: a1._id, ver: v0, mode: 'full' }] })
      const w = world([a1, t1])
      expect((await verdictsFor(BOB, [a1], w)).get(String(a1._id))?.verdict).to.equal('visible')
      expect((await verdictsFor(BOB, [t1], w)).get(String(t1._id))?.verdict).to.equal('hidden')
    })

    it('a parent’s earlier version is held against the tools it called, and one that kept none is not vouched for', async () => {
      const v0 = nextId()
      const oldLabel = label({ pub: true }, v0, 'old-hash')
      const step = (toolName: string) => ({ type: 'tool_call', toolName, status: 'completed' })
      const seenBy = async (reader: string, entry: Record<string, unknown>) => {
        const a1 = answer('Now from the handbook.', { labelHistory: [{ ver: v0, provenance: oldLabel, ...entry }] }, { pub: true })
        const t1 = answer('Built on the old one.', {}, { parents: [{ id: a1._id, ver: v0, mode: 'full' }] })
        return (await verdictsFor(reader, [t1], world([a1, t1]))).get(String(t1._id))?.verdict
      }
      const asked = String((answer('x') as { requestedBy?: unknown }).requestedBy)
      expect(await seenBy(BOB, { steps: [step('knowledgegraph__search')] })).to.equal('visible')
      // One called in a way its tool does not take was answered by the platform in its own words.
      const failed = { ...step('sql__execute_sql_query'), status: 'failed' }
      expect(await seenBy(BOB, { steps: [{ ...failed, errorCode: 'invalid_call' }] })).to.equal('visible')
      expect(await seenBy(BOB, { steps: [failed] })).to.equal('hidden')
      for (const entry of [{ steps: [step('jira__search_issues')] }, { steps: [], sourcesRead: {} }, {}]) {
        expect(await seenBy(BOB, entry), JSON.stringify(entry)).to.equal('hidden')
        expect(await seenBy(asked, entry), JSON.stringify(entry)).to.equal('visible')
      }
    })

    it('a parent whose version is gone hides the child from everyone but its asker', async () => {
      const a1 = answer('R says.', {}, { direct: { records: [R] } })
      const t1 = answer('Built on it.', {}, { parents: [{ id: a1._id, ver: 'no-such-version', mode: 'text' }] })
      const w = world([a1, t1])
      expect((await verdictsFor(CAROL, [t1], w)).get(String(t1._id))?.verdict).to.equal('hidden')
    })

    it('a parent row that no longer exists hides the child', async () => {
      const t1 = answer('Built on it.', {}, { parents: [{ id: nextId(), ver: nextId(), mode: 'text' }] })
      const w = world([t1])
      expect((await verdictsFor(CAROL, [t1], w)).get(String(t1._id))).to.include({ verdict: 'hidden', reason: 'parent' })
    })

    it('one access request covers a row and every version behind it', async () => {
      const a1 = answer('R says.', {}, { direct: { records: [R] } })
      const a2 = answer('R2 says.', {}, { direct: { records: [R2] }, parents: [{ id: a1._id, ver: a1.labelVer, mode: 'text' }] })
      const t1 = answer('Both.', {}, { parents: [{ id: a2._id, ver: a2.labelVer, mode: 'text' }] })
      const w = world([a1, a2, t1])
      await verdictsFor(CAROL, [t1], w)
      expect(w.asked).to.have.length(1)
      expect(w.asked[0]?.ids).to.have.members([R, R2])
    })
  })

  describe('a file the run read is judged by the answer whose run wrote it', () => {
    const FILE = 'art-board-summary'
    /** The parent a run's label names for a file it read or listed; `runId` is the run that wrote it. */
    const fileParent = (runId?: string) => ({ id: '', ver: '', mode: 'full', artifactId: FILE, ...(runId !== undefined && { runId }) })

    it('a later answer that only listed the file is shown to a reader who may see the answer that wrote it', async () => {
      const wrote = answer('Here is the checklist.', { runId: 'run-wrote' }, { pub: true })
      const later = answer('Anything else?', { runId: 'run-later' }, { parents: [fileParent('run-wrote')] }, CAROL)
      const w = world([wrote, later])
      expect((await verdictsFor(BOB, [later], w)).get(String(later._id))?.verdict).to.equal('visible')
      expect(w.runsAsked).to.deep.equal([{ sessionIds: [ROOM], runIds: ['run-wrote'] }])
    })

    it('it stays hidden from a reader the answer that wrote the file is hidden from, and is shown to one who can open it', async () => {
      const wrote = answer('R says.', { runId: 'run-wrote' }, { direct: { records: [R] } })
      const later = answer('Anything else?', { runId: 'run-later' }, { parents: [fileParent('run-wrote')] }, CAROL)
      const w = world([wrote, later])
      expect((await verdictsFor(BOB, [later], w)).get(String(later._id))).to.include({ verdict: 'hidden', reason: 'parent' })
      expect((await verdictsFor(IVY, [later], w)).get(String(later._id))?.verdict).to.equal('visible')
      expect((await verdictsFor(CAROL, [later], w)).get(String(later._id))?.verdict).to.equal('visible')
    })

    it("hidden from others when the answer that wrote the file is hidden from them, never from its own asker", async () => {
      const wrote = answer('Only Carol may read this.', { runId: 'run-wrote' }, { direct: { personal: [CAROL] } }, CAROL)
      const later = answer('Built on the file.', { runId: 'run-later' }, { parents: [fileParent('run-wrote')] }, DANA)
      const w = world([wrote, later])
      expect((await verdictsFor(BOB, [later], w)).get(String(later._id))).to.include({ verdict: 'hidden', reason: 'parent' })
      expect((await verdictsFor(DANA, [later], w)).get(String(later._id))).to.include({ verdict: 'visible', basis: 'asker' })
    })

    it('after a regenerate or an edit, the file is judged at the version its run wrote, archived on the row', async () => {
      const first = nextId()
      const edited = nextId()
      const readNothing = label({ pub: true }, first, 'first-hash')
      const readR = label({ direct: { records: [R] } }, edited, 'edited-hash')
      // The row was answered three times: run-first (read nothing), run-edited (read R), and now run-now (read R).
      const wrote = answer(
        'The latest answer, from R.',
        { runId: 'run-now', labelHistory: [{ ver: first, runId: 'run-first', provenance: readNothing, steps: [] }, { ver: edited, runId: 'run-edited', provenance: readR, steps: [] }] },
        { direct: { records: [R] } },
      )
      const fromFirst = answer('Listed the first file.', {}, { parents: [fileParent('run-first')] }, CAROL)
      const fromEdited = answer('Listed the edited file.', {}, { parents: [fileParent('run-edited')] }, CAROL)
      const fromNow = answer('Listed the latest file.', {}, { parents: [fileParent('run-now')] }, CAROL)
      const w = world([wrote, fromFirst, fromEdited, fromNow])
      const bob = await verdictsFor(BOB, [fromFirst, fromEdited, fromNow], w)
      expect(bob.get(String(fromFirst._id))?.verdict).to.equal('visible')
      expect(bob.get(String(fromEdited._id))).to.include({ verdict: 'hidden', reason: 'parent' })
      expect(bob.get(String(fromNow._id))).to.include({ verdict: 'hidden', reason: 'parent' })
    })

    it('one access request covers the answer and the answer that wrote its file', async () => {
      const wrote = answer('R2 says.', { runId: 'run-wrote' }, { direct: { records: [R2] } })
      const later = answer('And R.', {}, { direct: { records: [R] }, parents: [fileParent('run-wrote')] }, CAROL)
      const w = world([wrote, later])
      await verdictsFor(IVY, [later], w)
      expect(w.asked).to.have.length(1)
      expect(w.asked[0]?.ids).to.have.members([R, R2])
    })

    // With the collaborative-chats flag off no turn holds a lease, so no answer is stamped with its run: the run is
    // named only by the answer's own steps. A shared chat's reader must still see an answer built on the file.
    describe('an answer saved without a lease names its run only in its steps', () => {
      const steps = (runId: string) => [{ type: 'text', content: 'Making it.', runId }, { type: 'tool_call', toolName: 'artifacts__save_artifact', runId }]

      it('the answer that wrote the file is found by its steps, and the later answer is shown', async () => {
        const wrote = answer('Created five_jokes.pdf.', { parts: steps('run-wrote') }, { pub: true })
        const later = answer('Added five more jokes.', { parts: steps('run-later') }, { parents: [fileParent('run-wrote')] }, CAROL)
        const w = world([wrote, later])
        expect((await verdictsFor(BOB, [later], w)).get(String(later._id))?.verdict).to.equal('visible')
      })

      it('it still hides the later answer from a reader the writing answer is hidden from', async () => {
        const wrote = answer('R says.', { parts: steps('run-wrote') }, { direct: { records: [R] } })
        const later = answer('Built on the file.', { parts: steps('run-later') }, { parents: [fileParent('run-wrote')] }, CAROL)
        const w = world([wrote, later])
        expect((await verdictsFor(BOB, [later], w)).get(String(later._id))).to.include({ verdict: 'hidden', reason: 'parent' })
        expect((await verdictsFor(IVY, [later], w)).get(String(later._id))?.verdict).to.equal('visible')
      })

      it("a sub-agent's step is passed over for the answer's own run", async () => {
        const wrote = answer('Delegated.', { parts: [{ type: 'sub_agent', runId: 'run-child', parts: [{ type: 'text', content: 'Making it.' }] }, ...steps('run-root')] }, { pub: true })
        const later = answer('Built on the file.', {}, { parents: [fileParent('run-root')] }, CAROL)
        const w = world([wrote, later])
        w.deps.runs = async () => [wrote]
        expect((await verdictsFor(BOB, [later], w)).get(String(later._id))?.verdict).to.equal('visible')
      })

      it("a sub-agent's nested steps never name the answer as the writer", async () => {
        const wrote = answer('Delegated.', { parts: [{ type: 'tool_call', runId: 'run-root', parts: [{ type: 'text', runId: 'run-child' }] }] }, { pub: true })
        const later = answer('Built on the file.', {}, { parents: [fileParent('run-child')] }, CAROL)
        const w = world([wrote, later])
        expect((await verdictsFor(BOB, [later], w)).get(String(later._id))).to.include({ verdict: 'hidden', reason: 'parent' })
      })
    })

    describe('a writer that cannot be found hides the answer from everyone but its asker, as before', () => {
      it('a file parent naming no run (a label written before runs were named)', async () => {
        const wrote = answer('Here is the checklist.', { runId: 'run-wrote' }, { pub: true })
        const later = answer('Anything else?', {}, { parents: [fileParent()] }, CAROL)
        const w = world([wrote, later])
        expect((await verdictsFor(BOB, [later], w)).get(String(later._id))).to.include({ verdict: 'hidden', reason: 'parent' })
        expect((await verdictsFor(CAROL, [later], w)).get(String(later._id))?.verdict).to.equal('visible')
        expect(w.runsAsked).to.deep.equal([])
      })

      it('a run no answer of this chat wrote', async () => {
        const elsewhere = answer('In another chat.', { runId: 'run-wrote', sessionId: nextId() }, { pub: true })
        const later = answer('Anything else?', {}, { parents: [fileParent('run-wrote')] }, CAROL)
        const w = world([elsewhere, later])
        expect((await verdictsFor(BOB, [later], w)).get(String(later._id))).to.include({ verdict: 'hidden', reason: 'parent' })
        expect((await verdictsFor(CAROL, [later], w)).get(String(later._id))?.verdict).to.equal('visible')
      })

      it('a lookup that fails', async () => {
        const wrote = answer('Here is the checklist.', { runId: 'run-wrote' }, { pub: true })
        const later = answer('Anything else?', {}, { parents: [fileParent('run-wrote')] }, CAROL)
        const w = world([wrote, later])
        w.deps.runs = async () => {
          throw new Error('store down')
        }
        expect((await verdictsFor(BOB, [later], w)).get(String(later._id))).to.include({ verdict: 'hidden', reason: 'parent' })
      })

      it('a writer the store returns without the run asked for is not taken', async () => {
        const other = answer('Some other answer.', { runId: 'run-other' }, { pub: true })
        const later = answer('Anything else?', {}, { parents: [fileParent('run-wrote')] }, CAROL)
        const w = world([other, later])
        w.deps.runs = async () => [other]
        expect((await verdictsFor(BOB, [later], w)).get(String(later._id))).to.include({ verdict: 'hidden', reason: 'parent' })
      })
    })
  })

  describe("an answer given its project's instructions is for those who can open the project", () => {
    const PROJECT = 'a0000000000000000000000a'
    // Dana, Carol and Ivy can open the project; Bob is in the chat by name alone.
    const opensProject = new Set([DANA, CAROL, IVY])
    const projectWorld = (rows: ReaderRow[]): World => {
      const w = world(rows)
      w.deps.canReadProject = async (who, pid) => pid === PROJECT && opensProject.has(who.userId)
      return w
    }
    // As the AI backend labels a run whose request sent the instructions with their project.
    const given = (): ReaderRow & Record<string, unknown> =>
      answer('Three short bullets, as the project asks.', {}, { direct: { projects: [PROJECT] } })

    it('a member who can open the project reads it; one who cannot gets the note', async () => {
      const a = given()
      const w = projectWorld([a])
      for (const [who, expected] of [
        [DANA, 'visible'],
        [CAROL, 'visible'],
        [IVY, 'visible'],
        [BOB, 'hidden'],
      ] as const) {
        const v = (await verdictsFor(who, [a], w)).get(String(a._id))
        expect(v?.verdict, who).to.equal(expected)
        if (expected === 'hidden') expect(v?.reason).to.equal('sources')
      }
    })

    it('a follow-up built on it is judged by the project as well', async () => {
      const a = given()
      const t1 = answer('And the next step.', {}, { parents: [{ id: a._id, ver: a.labelVer, mode: 'full' }] })
      const w = projectWorld([a, t1])
      expect((await verdictsFor(CAROL, [t1], w)).get(String(t1._id))?.verdict).to.equal('visible')
      expect((await verdictsFor(BOB, [t1], w)).get(String(t1._id))).to.include({ verdict: 'hidden', reason: 'parent' })
    })

    it('a project check that cannot run hides it until it can', async () => {
      const a = given()
      const w = world([a])
      expect((await verdictsFor(CAROL, [a], w)).get(String(a._id))?.verdict).to.equal('unchecked')
    })

    it('its asker can share it, with everyone or with Bob, and Bob then reads its text', async () => {
      const a = given()
      const w = projectWorld([a])
      expect(await widenOK(a, String(a.labelVer), 'everyone', { deps: w.deps, session })).to.deep.equal({ ok: true })
      expect(await widenOK(a, String(a.labelVer), { userIds: [BOB, CAROL] }, { deps: w.deps, session })).to.deep.equal({
        ok: true,
        cannotOpen: [BOB],
      })
      a.consent = { by: DANA, at: T1, ver: a.labelVer, scope: 'people' }
      a.consentTo = [{ userId: BOB, memberSince: memberSinceOf(session, BOB) }]
      expect((await verdictsFor(BOB, [a], w)).get(String(a._id))?.verdict).to.equal('consented')
    })

    it('instructions sent with no project still leave the answer to its asker, unshared', async () => {
      const a = answer('Three short bullets.', {}, {
        complete: false,
        incomplete: ['untagged_prompt_part:project_instructions'],
      })
      const w = projectWorld([a])
      expect((await verdictsFor(DANA, [a], w)).get(String(a._id))?.verdict).to.equal('visible')
      expect((await verdictsFor(CAROL, [a], w)).get(String(a._id))).to.include({ verdict: 'hidden', reason: 'label_incomplete' })
      expect(await widenOK(a, String(a.labelVer), 'everyone', { deps: w.deps, session })).to.include({ ok: false })
    })
  })

  describe("an answer given its project's instructions, once the project is deleted: its asker keeps it", () => {
    const PROJECT = 'a0000000000000000000000a'
    // Dana, Carol and Ivy could open the project; Bob is in the chat by name alone.
    const opensProject = new Set([DANA, CAROL, IVY])
    /** The project deleted, for anyone who asks; or still there, with `left` no longer in it. */
    const projectWorld = (rows: ReaderRow[], project: { deleted: true } | { left: string[] }): World => {
      const w = world(rows)
      w.deps.canReadProject = async (who, pid) => {
        if (pid !== PROJECT) return undefined
        if ('deleted' in project) return 'deleted'
        return opensProject.has(who.userId) && !project.left.includes(who.userId)
      }
      return w
    }
    const DELETED = { deleted: true } as const
    // As the AI backend labels a run whose request sent the instructions with their project.
    const given = (over: Record<string, unknown> = {}, requestedBy = DANA): ReaderRow & Record<string, unknown> =>
      answer('Three short bullets, as the project asks.', {}, { direct: { projects: [PROJECT] }, ...over }, requestedBy)
    const perRecordView = async <M extends object>(rows: M[]): Promise<M[]> => rows
    const told = async (who: string, row: ReaderRow, w: World) => {
      const view = (await readerView(reader(who), session, [row], { deps: w.deps, member: true, perRecordView })).rows[0] as Record<string, unknown>
      return { content: view.content, reason: (view.answerHidden as { reason?: unknown } | undefined)?.reason }
    }
    const GONE = { content: "You can't see this answer. A source it used was deleted.", reason: 'deleted' }

    it('its asker still reads it, by its label', async () => {
      const a = given()
      const w = projectWorld([a], DELETED)
      // Judged by its label, not let through as a check that could not settle (`basis: 'asker'`).
      expect((await verdictsFor(DANA, [a], w)).get(String(a._id))).to.include({ verdict: 'visible', basis: 'label' })
      expect((await told(DANA, a, w)).content).to.equal(a.content)
    })

    it('its asker who left the project, which is still there, still reads it: no label hides an answer from its asker', async () => {
      const a = given()
      const w = projectWorld([a], { left: [DANA] })
      expect((await verdictsFor(DANA, [a], w)).get(String(a._id))).to.include({ verdict: 'visible', basis: 'asker' })
      expect((await told(DANA, a, w)).content).to.equal(a.content)
      // The same for an answer whose record she can no longer open: the per-record view decides it, as on main (here
      // one that lets everything through).
      const r = answer('R says.', {}, { direct: { records: [R] } })
      const lostR = world([r])
      lostR.deps.readable = async (_who, ids) => ({ readable: new Set(), asked: new Set(ids), deleted: new Set(), failed: false, validUntil: Date.now() + 30_000 })
      expect((await told(DANA, r, lostR)).content).to.equal(r.content)
      expect(await told(CAROL, r, lostR)).to.deep.include({ reason: 'no_access' })
      // Carol, still in it, reads it.
      expect((await verdictsFor(CAROL, [a], w)).get(String(a._id))?.verdict).to.equal('visible')
    })

    it('nobody else reads it, whether they could open the project or not: a source it used was deleted', async () => {
      const a = given()
      const w = projectWorld([a], DELETED)
      for (const who of [CAROL, IVY, BOB]) {
        expect((await verdictsFor(who, [a], w)).get(String(a._id)), who).to.include({ verdict: 'hidden', reason: 'deleted' })
        expect(await told(who, a, w), who).to.deep.equal(GONE)
      }
    })

    it('with records she can still open, she reads it; with one she lost, or one someone else can not open, it hides', async () => {
      const a = given({ direct: { projects: [PROJECT], records: [R] } })
      const b = given({ direct: { projects: [PROJECT], records: [R2] } })
      const w = projectWorld([a, b], DELETED)
      expect((await verdictsFor(DANA, [a], w)).get(String(a._id))).to.include({ verdict: 'visible', basis: 'label' })
      // Ivy can open R and not R2: what she can't open now outweighs the deleted project.
      expect((await verdictsFor(IVY, [b], w)).get(String(b._id))).to.include({ verdict: 'hidden', reason: 'sources' })
      const lost = given({ direct: { projects: [PROJECT], records: [R] } })
      const gone = projectWorld([lost], DELETED)
      gone.deps.readable = async (_who, ids) => ({ readable: new Set(), asked: new Set(ids), deleted: new Set(), failed: false, validUntil: Date.now() + 30_000 })
      // Her own: the per-record view decides it, as on main.
      expect((await verdictsFor(DANA, [lost], gone)).get(String(lost._id))).to.include({ verdict: 'visible', basis: 'asker' })
      expect((await verdictsFor(IVY, [lost], gone)).get(String(lost._id))).to.include({ verdict: 'hidden', reason: 'sources' })
    })

    it('her follow-ups built on it stay hers; what anyone else built on it is no longer theirs', async () => {
      const a = given()
      const t1 = given({ parents: [{ id: a._id, ver: a.labelVer, mode: 'text' }] })
      const t2 = answer('From the table above.', {}, { parents: [{ id: t1._id, ver: t1.labelVer, mode: 'full' }] })
      // Carol's, in the project chat: it was given the instructions too, and Dana's answer as text.
      const c1 = given({ parents: [{ id: a._id, ver: a.labelVer, mode: 'text' }] }, CAROL)
      // Carol's, given only Dana's answer: it names no project of its own.
      const c2 = answer('Agreed.', {}, { parents: [{ id: a._id, ver: a.labelVer, mode: 'text' }] }, CAROL)
      const w = projectWorld([a, t1, t2, c1, c2], DELETED)
      const dana = await verdictsFor(DANA, [a, t1, t2, c1, c2], w)
      for (const r of [a, t1, t2, c2]) expect(dana.get(String(r._id)), String(r.content)).to.include({ verdict: 'visible', basis: 'label' })
      expect(dana.get(String(c1._id))).to.include({ verdict: 'hidden', reason: 'deleted' })
      const carol = await verdictsFor(CAROL, [t1, t2, c1, c2], w)
      expect(carol.get(String(t1._id))).to.include({ verdict: 'hidden', reason: 'deleted' })
      expect(carol.get(String(t2._id))).to.include({ verdict: 'hidden', reason: 'parent' })
      // Her own: an answer is never hidden from its own asker, whatever it was built on.
      expect(carol.get(String(c1._id))).to.include({ verdict: 'visible', basis: 'asker' })
      expect(carol.get(String(c2._id))).to.include({ verdict: 'visible', basis: 'asker' })
      expect((await told(CAROL, c1, w)).content).to.equal(c1.content)
      // Bob, who asked neither, reads neither.
      const bob = await verdictsFor(BOB, [c1, c2], w)
      for (const r of [c1, c2]) expect(bob.get(String(r._id))?.verdict).to.equal('hidden')
    })

    it('reaches no model now, hers included: shown to her, but a deleted source counts as a lost one for what a model is given', async () => {
      const a = given()
      const w = projectWorld([a], DELETED)
      for (const extra of [{}, { replyTargetId: String(a._id) }]) {
        const [dana] = (await includableRows(reader(DANA), session, [a], { deps: w.deps, ...extra })) as Array<Record<string, unknown>>
        expect(dana, JSON.stringify(extra)).to.include({ content: '' })
        expect(dana).to.not.have.property('_ref')
      }
      const [carol] = (await includableRows(reader(CAROL), session, [a], { deps: w.deps })) as Array<Record<string, unknown>>
      expect(carol).to.include({ content: '' })
      expect(carol).to.not.have.property('_ref')
      expect(await fullOK(reader(DANA), a, String(a.labelVer), { deps: w.deps, session })).to.equal(true)
      expect(await fullOK(reader(CAROL), a, String(a.labelVer), { deps: w.deps, session })).to.equal(false)
    })

    it('a share of it is refused as one of an answer whose record was deleted is, and a share given before stands as that one does', async () => {
      const a = given()
      const r = answer('R says.', {}, { direct: { records: [R] } })
      const w = world([a, r], { deleted: [R] })
      w.deps.canReadProject = async (_who, pid) => (pid === PROJECT ? 'deleted' : undefined)
      for (const row of [r, a]) {
        const ver = String(row.labelVer)
        const label = String(row.content)
        for (const audience of ['everyone' as const, { userIds: [BOB] }]) {
          expect(await widenOK(row, ver, audience, { deps: w.deps, session }), `${label} ${JSON.stringify(audience)}`).to.deep.equal({ ok: false, code: 'SHARE_NOT_WIDENABLE' })
        }
        expect(await whyNotWidenable(row, ver, { deps: w.deps, session }), label).to.deep.equal({ ok: false, code: 'SHARE_NOT_WIDENABLE' })
        // Shared with Bob before the delete: he still reads its text, as a share shows it.
        row.consent = { by: DANA, at: T1, ver: row.labelVer, scope: 'people' }
        row.consentTo = [{ userId: BOB, memberSince: memberSinceOf(session, BOB) }]
        expect((await verdictsFor(BOB, [row], w)).get(String(row._id))?.verdict, label).to.equal('consented')
        expect((await verdictsFor(CAROL, [row], w)).get(String(row._id)), label).to.include({ verdict: 'hidden', reason: 'deleted' })
      }
    })
  })

  describe('an answer shared with the reader', () => {
    it('a share with everyone shows Bob its text alone, and lets a follow-up that quoted it as text through', async () => {
      const a1 = answer('R says.', {}, { direct: { records: [R] } })
      a1.consent = { by: DANA, at: T1, ver: a1.labelVer, scope: 'everyone' }
      const t1 = answer('As shared.', {}, { parents: [{ id: a1._id, ver: a1.labelVer, mode: 'text' }] })
      const w = world([a1, t1])
      expect((await verdictsFor(BOB, [a1], w)).get(String(a1._id))?.verdict).to.equal('consented')
      expect((await verdictsFor(BOB, [t1], w)).get(String(t1._id))?.verdict).to.equal('visible')
    })

    it('a share covers only the version shared, and never a parent given in full', async () => {
      const a1 = answer('R says.', {}, { direct: { records: [R] } })
      a1.consent = { by: DANA, at: T1, ver: 'an-older-version', scope: 'everyone' }
      const w = world([a1])
      expect((await verdictsFor(BOB, [a1], w)).get(String(a1._id))?.verdict).to.equal('hidden')
      const a2 = answer('R says.', {}, { direct: { records: [R] } })
      a2.consent = { by: DANA, at: T1, ver: a2.labelVer, scope: 'everyone' }
      const t1 = answer('Full.', {}, { parents: [{ id: a2._id, ver: a2.labelVer, mode: 'full' }] })
      const w2 = world([a2, t1])
      expect((await verdictsFor(BOB, [t1], w2)).get(String(t1._id))?.verdict).to.equal('hidden')
    })

    it('a share with Bob reaches Bob, under the membership it was made for, and nobody else', async () => {
      const a1 = answer('R says.', {}, { direct: { records: [R] } })
      a1.consent = { by: DANA, at: T1, ver: a1.labelVer, scope: 'people' }
      a1.consentTo = [{ userId: BOB, memberSince: memberSinceOf(session, BOB) }]
      const w = world([a1])
      expect((await verdictsFor(BOB, [a1], w)).get(String(a1._id))?.verdict).to.equal('consented')
      expect((await verdictsFor(PRIYA, [a1], w)).get(String(a1._id))?.verdict).to.equal('hidden')
      // Bob removed and added again: a new membership, which the share was not made for.
      const readded = { ...session, sharedWith: [{ userId: BOB, accessLevel: 'write', addedAt: T2 }] }
      const again = await visibleRows(reader(BOB), readded, [a1], { deps: w.deps })
      expect(again.get(String(a1._id))?.verdict).to.equal('hidden')
    })

    it('a share never covers someone who is not a member now', () => {
      const a1 = answer('R says.', {}, { direct: { records: [R] } })
      a1.consent = { by: DANA, at: T1, ver: a1.labelVer, scope: 'everyone' }
      expect(consentCovers(a1, String(a1.labelVer), { userId: ZED, orgId: ORG })).to.equal(false)
      expect(consentCovers(a1, String(a1.labelVer), { userId: BOB, orgId: ORG, member: true })).to.equal(true)
    })

    it('a shared copy in the chat is text for its members', async () => {
      const copy = { _id: nextId(), sessionId: ROOM, messageType: 'shared_answer', authorUserId: DANA, requestedBy: DANA, content: 'Shared.' }
      const w = world([copy])
      expect((await verdictsFor(BOB, [copy], w)).get(copy._id)?.verdict).to.equal('consented')
    })
  })

  describe('answers written before labels', () => {
    it('while nothing records when the rules started for the chat, every member reads them as before', async () => {
      const a = answer('Before labels.', {}, null)
      delete a.labelVer
      const w = world([a])
      w.deps.switchAt = async () => undefined
      expect((await verdictsFor(PRIYA, [a], w)).get(String(a._id))?.verdict).to.equal('visible')
    })

    it('a switch time that cannot be read leaves them to their asker and the owner', async () => {
      const a = answer('Before labels.', {}, null, CAROL)
      delete a.labelVer
      const w = world([a])
      w.deps.switchAt = () => Promise.reject(new Error('down'))
      expect((await verdictsFor(BOB, [a], w)).get(String(a._id))?.verdict).to.equal('hidden')
      expect((await verdictsFor(DANA, [a], w)).get(String(a._id))?.verdict).to.equal('visible')
      expect((await verdictsFor(CAROL, [a], w)).get(String(a._id))?.verdict).to.equal('visible')
    })

    const legacy = (): ReaderRow & Record<string, unknown> => {
      const row = answer('Before labels.', {}, null)
      delete row.labelVer
      return row
    }

    it('its asker and those who could read the chat before labels started keep the per-record view', async () => {
      const a = legacy()
      const w = world([a])
      expect((await verdictsFor(DANA, [a], w)).get(String(a._id))?.verdict).to.equal('visible')
      expect((await verdictsFor(BOB, [a], w)).get(String(a._id))?.verdict).to.equal('visible')
    })

    it('someone added since is not one of them: the answer is its asker\'s alone for Priya', async () => {
      const a = legacy()
      const w = world([a])
      expect((await verdictsFor(PRIYA, [a], w)).get(String(a._id))).to.include({ verdict: 'hidden', reason: 'label_missing' })
    })

    describe('the switch is when the privacy rules started for the chat', () => {
      // T1 is when this build first served (the boot stamp's record). Priya is added at T2, after it.
      const PROJECT = '7a0000000000000000000007'
      /** An answer from before labels, written before any stamp below. */
      const old = (): ReaderRow & Record<string, unknown> => ({ ...legacy(), createdAt: new Date('2026-10-01T08:00:00Z') })
      const verdictIn = async (chat: ReaderSession, who: string, row: ReaderRow, w: World) =>
        (await visibleRows(reader(who), chat, [row], { deps: w.deps, member: true })).get(String(row._id))

      it('a chat stamped before the boot stamp recorded its time started then: someone added in between is not an earlier reader', async () => {
        const STAMPED_AT = new Date('2026-10-01T12:00:00Z')
        const between = new Date('2026-10-01T18:00:00Z')
        const chat: ReaderSession = {
          ...session,
          privacyStampedAt: STAMPED_AT,
          sharedWith: [
            { userId: BOB, accessLevel: 'write', addedAt: T0 },
            { userId: PRIYA, accessLevel: 'write', addedAt: between },
          ],
        }
        const a = old()
        const w = world([a])
        expect(await verdictIn(chat, PRIYA, a, w)).to.include({ verdict: 'hidden', reason: 'label_missing' })
        expect(await verdictIn(chat, BOB, a, w)).to.include({ verdict: 'visible' })
      })

      it('a chat stamped after the rules started still started with them: its stamp alone is not the switch', async () => {
        // Stamped a day after Priya joined (as when a chat first becomes a group chat after the upgrade).
        const chat: ReaderSession = { ...session, privacyStampedAt: new Date('2026-10-04T10:00:00Z') }
        const a = old()
        const w = world([a])
        expect(await verdictIn(chat, PRIYA, a, w)).to.include({ verdict: 'hidden', reason: 'label_missing' })
        expect(await verdictIn(chat, BOB, a, w)).to.include({ verdict: 'visible' })
      })

      it('before the boot stamp records its time, a chat\'s own stamp says when the rules started for it', async () => {
        const a = old()
        const w = world([a])
        w.deps.switchAt = async () => undefined
        const stamped: ReaderSession = { ...session, privacyStampedAt: T1 }
        expect(await verdictIn(stamped, PRIYA, a, w)).to.include({ verdict: 'hidden', reason: 'label_missing' })
        expect(await verdictIn(stamped, BOB, a, w)).to.include({ verdict: 'visible' })
      })

      describe('a reader the chat reaches through its project', () => {
        const inProject = (over: Partial<ReaderSession> = {}): ReaderSession => ({
          ...session,
          sharedWith: [],
          projectId: PROJECT,
          projectVisibility: 'project',
          ...over,
        })

        it('reads as before when the chat was visible to the project with no change recorded since', async () => {
          const a = old()
          const w = world([a])
          expect(await verdictIn(inProject(), ZED, a, w)).to.include({ verdict: 'visible' })
        })

        it('gets the rule after labels when the chat became visible to the project under the rules', async () => {
          const a = old()
          const w = world([a])
          expect(await verdictIn(inProject({ projectVisibleAt: T2 }), ZED, a, w)).to.include({ verdict: 'hidden', reason: 'label_missing' })
        })

        it('gets it too when that change was made before the boot stamp recorded its time', async () => {
          // Made visible between the build's start and its boot stamp's record, which is later than both.
          const a = old()
          const w = world([a])
          w.deps.switchAt = async () => T2.getTime()
          expect(await verdictIn(inProject({ projectVisibleAt: T1 }), ZED, a, w)).to.include({ verdict: 'hidden', reason: 'label_missing' })
          // The owner and her own share rows are not affected.
          expect(await verdictIn(inProject({ projectVisibleAt: T1 }), DANA, a, w)).to.include({ verdict: 'visible' })
        })

        it('a stored verdict is not served once the chat became visible to the project', async () => {
          const a = old()
          const w = world([a], { epochs: { values: async (keys) => keys.map(() => '1') } })
          expect(await verdictIn(inProject(), ZED, a, w)).to.include({ verdict: 'visible' })
          expect(await verdictIn(inProject({ projectVisibleAt: T2 }), ZED, a, w)).to.include({ verdict: 'hidden', reason: 'label_missing' })
        })
      })
    })

    describe('an answer built on ones from before labels', () => {
      const withSteps = (): ReaderRow & Record<string, unknown> => ({
        ...legacy(),
        parts: [{ type: 'tool_call', resultSummary: 'step' }, { type: 'text', content: 'Before labels.' }],
        referenceData: [{ name: 'R', metadata: { recordId: R } }],
      })

      it("the asker's own answer from before labels goes to her model as text where others read the chat, whole where only she does", async () => {
        // The room before Priya joined, so every member could read it then, and a turn that names no source.
        const earlier: ReaderSession = { ...session, sharedWith: (session.sharedWith as unknown[]).slice(0, 3) as never }
        const q = question('What happened before?')
        const a = { ...withSteps(), referenceData: [] }
        const w = world([q, a])
        const [, shared] = await includableRows(reader(DANA), earlier, [q, a], { deps: w.deps })
        expect(shared).to.include({ content: 'Before labels.', _ver: 'legacy' })
        expect((shared as Record<string, unknown>).parts).to.deep.equal([])
        const solo: ReaderSession = { _id: ROOM, orgId: ORG, userId: DANA, sharedWith: [] }
        const [, alone] = await includableRows(reader(DANA), solo, [q, a], { deps: w.deps })
        expect((alone as Record<string, unknown>).parts).to.have.length(2)
        const [, whole] = await includableRows(reader(DANA), solo, [q, withSteps()], { deps: world([q, withSteps()]).deps })
        expect((whole as Record<string, unknown>).referenceData, 'one that names a source, where only she reads').to.have.length(1)
      })

      const oldFile = (over: Record<string, unknown> = {}) => ({
        id: '',
        ver: '',
        mode: 'full',
        artifactId: 'art-board',
        conversationId: ROOM,
        writtenAt: T0.getTime(),
        ...over,
      })

      it('a file written before the rules started lets those who could read its chat then read an answer built on it', async () => {
        const built = answer('From the board file.', {}, { parents: [oldFile()] })
        const w = world([built])
        expect((await verdictsFor(BOB, [built], w)).get(String(built._id))?.verdict).to.equal('visible')
        expect((await verdictsFor(PRIYA, [built], w)).get(String(built._id))).to.include({ verdict: 'hidden', reason: 'parent' })
        expect((await verdictsFor(DANA, [built], w)).get(String(built._id))?.verdict).to.equal('visible')
      })

      it("a file written since, or one whose record said nothing of its chat or time, is its asker's alone", async () => {
        for (const parent of [oldFile({ writtenAt: T2.getTime() }), oldFile({ writtenAt: undefined }), oldFile({ conversationId: undefined })]) {
          const built = answer('From a file.', {}, { parents: [parent] })
          const w = world([built])
          expect((await verdictsFor(BOB, [built], w)).get(String(built._id)), JSON.stringify(parent)).to.include({ verdict: 'hidden', reason: 'parent' })
          expect((await verdictsFor(DANA, [built], w)).get(String(built._id))?.verdict).to.equal('visible')
        }
      })

      it('an answer built on one that read such a file is judged the same, through its closure: each later answer of an upgraded room', async () => {
        const first = answer('From the board file.', {}, { parents: [oldFile()] })
        const next = answer('And so the board says ship.', {}, { parents: [{ id: first._id, ver: first.labelVer, mode: 'text' }] }, CAROL)
        const after = answer('Shipping it.', {}, { parents: [{ id: next._id, ver: next.labelVer, mode: 'full' }] }, IVY)
        const w = world([first, next, after])
        const verdicts = await verdictsFor(BOB, [next, after], w)
        expect(verdicts.get(String(next._id))?.verdict).to.equal('visible')
        expect(verdicts.get(String(after._id))?.verdict).to.equal('visible')
        expect((await verdictsFor(PRIYA, [next], w)).get(String(next._id))).to.include({ verdict: 'hidden', reason: 'parent' })
      })

      it('two versions of one file are told apart by when each was written', async () => {
        const early = answer('From the board, as it was.', {}, { parents: [oldFile()] })
        const late = answer('From the board, as it is now.', {}, { parents: [oldFile({ writtenAt: T2.getTime() })] })
        const w = world([early, late])
        const verdicts = await verdictsFor(BOB, [early, late], w)
        expect(verdicts.get(String(early._id))?.verdict).to.equal('visible')
        expect(verdicts.get(String(late._id))).to.include({ verdict: 'hidden', reason: 'parent' })
      })

      it("a file of another chat is judged by that chat's own readers", async () => {
        const OTHER = '0c0000000000000000000009'
        const built = answer('From her other chat.', {}, { parents: [oldFile({ conversationId: OTHER })] })
        const w = world([built])
        w.deps.chats = async () =>
          new Map([[OTHER, { _id: OTHER, orgId: ORG, userId: DANA, sharedWith: [{ userId: CAROL, accessLevel: 'read', addedAt: T0 }] }]])
        expect((await verdictsFor(CAROL, [built], w)).get(String(built._id))?.verdict).to.equal('visible')
        expect((await verdictsFor(BOB, [built], w)).get(String(built._id))).to.include({ verdict: 'hidden', reason: 'parent' })
      })
    })

    describe('an answer with no label written after the chat took on the privacy rules', () => {
      // The chat became a group chat under the rules between T1 and T2. A build without the rules (an older replica
      // during a deploy) can still write an answer with no label after that: it is not an answer from before labels.
      const STAMPED_AT = new Date('2026-10-02T12:00:00Z')
      const stamped: ReaderSession = { ...session, privacyStampedAt: STAMPED_AT }
      const written = (at: Date, over: Record<string, unknown> = {}) => {
        const row = legacy()
        row.createdAt = at
        Object.assign(row, over)
        return row
      }
      const verdictIn = async (chat: ReaderSession, who: string, row: ReaderRow, w: World) =>
        (await visibleRows(reader(who), chat, [row], { deps: w.deps, member: true })).get(String(row._id))

      it('is its asker\'s alone: Bob, who read the chat before labels, does not see it', async () => {
        const a = written(T2)
        const w = world([a])
        expect(await verdictIn(stamped, BOB, a, w)).to.include({ verdict: 'hidden', reason: 'label_missing' })
        expect(await verdictIn(stamped, DANA, a, w)).to.include({ verdict: 'visible' })
      })

      it('an answer with no label written before the stamp keeps the view from before labels', async () => {
        const a = written(T1)
        const w = world([a])
        expect(await verdictIn(stamped, BOB, a, w)).to.include({ verdict: 'visible' })
      })

      it('a row read without its write time counts from its id: one made after the stamp is not from before labels', async () => {
        const after = written(T2, { _id: `${Math.floor(T2.getTime() / 1000).toString(16)}0000000000000001` })
        delete after.createdAt
        const before = written(T1, { _id: `${Math.floor(T1.getTime() / 1000).toString(16)}0000000000000002` })
        delete before.createdAt
        const w = world([after, before])
        expect(await verdictIn(stamped, BOB, after, w)).to.include({ verdict: 'hidden', reason: 'label_missing' })
        expect(await verdictIn(stamped, BOB, before, w)).to.include({ verdict: 'visible' })
      })

      it('a chat with no stamp keeps the view from before labels for its earlier readers', async () => {
        const a = written(T2)
        const w = world([a])
        expect(await verdictIn(session, BOB, a, w)).to.include({ verdict: 'visible' })
      })

      it("goes empty to Bob's model, and to its asker's where others read the chat: no member but her could read it; whole where only she does", async () => {
        const q = question('And then?')
        const a = written(T2)
        const w = world([q, a])
        const bob = await includableRows(reader(BOB), stamped, [q, a], { deps: w.deps })
        expect(bob[1]).to.include({ content: '' })
        const dana = await includableRows(reader(DANA), stamped, [q, a], { deps: w.deps })
        expect(dana[1]).to.include({ content: '' })
        expect(dana[1]).to.not.have.property('_ref')
        const alone = await includableRows(reader(DANA), { ...stamped, sharedWith: [] }, [q, a], { deps: w.deps })
        expect(alone[1]).to.include({ content: 'Before labels.' })
      })

      it('a row read with no id is shown to its asker alone', async () => {
        const a = written(T2)
        delete a._id
        const w = world([])
        const shown = await readerView(reader(BOB), stamped, [a], { deps: w.deps, member: true })
        expect((shown.rows[0] as { content?: unknown }).content).to.not.equal('Before labels.')
        const own = await readerView(reader(DANA), stamped, [a], { deps: w.deps, member: true })
        expect((own.rows[0] as { content?: unknown }).content).to.equal('Before labels.')
      })
    })
  })

  describe('a failed run, judged by the label it was sent with', () => {
    it('reaches those who can open what it read, and nobody else; a failure that read nothing reaches every member', async () => {
      const readR = answer('The model stopped.', { messageType: 'error' }, { direct: { records: [R] } })
      const plain = answer('The model is down.', { messageType: 'error' }, { pub: true })
      const unlabelled = answer('The model is down.', { messageType: 'error' }, null)
      const w = world([readR, plain, unlabelled])
      const carol = await verdictsFor(CAROL, [readR, plain, unlabelled], w)
      const bob = await verdictsFor(BOB, [readR, plain, unlabelled], w)
      expect(carol.get(String(readR._id))?.verdict).to.equal('visible')
      expect(bob.get(String(readR._id))?.verdict).to.equal('hidden')
      expect(bob.get(String(plain._id))?.verdict).to.equal('visible')
      expect(bob.get(String(unlabelled._id))?.verdict).to.equal('hidden')
      expect((await verdictsFor(DANA, [unlabelled], w)).get(String(unlabelled._id))?.verdict).to.equal('visible')
    })
  })

  describe('cards follow their answer; steps are their asker\'s alone', () => {
    it("Dana's card goes with her answer: Carol, who sees the answer, sees it; Bob does not", async () => {
      const q = question('What does R say?')
      const card = { _id: nextId(), sessionId: ROOM, messageType: 'tool_call', requestedBy: DANA, content: 'card' }
      const a = answer('R says.', {}, { direct: { records: [R] } })
      const w = world([q, card, a])
      expect((await verdictsFor(DANA, [q, card, a], w)).get(card._id)?.verdict).to.equal('visible')
      expect((await verdictsFor(CAROL, [q, card, a], w)).get(card._id)?.verdict).to.equal('visible')
      const bob = await verdictsFor(BOB, [q, card, a], w)
      expect(bob.get(card._id)?.verdict).to.equal('hidden')
      expect(bob.get(String(q._id))?.verdict).to.equal('visible')
    })

    it('a card read without its answer is its asker\'s alone', async () => {
      const card = { _id: nextId(), sessionId: ROOM, messageType: 'tool_call', requestedBy: DANA, content: 'card' }
      const w = world([card])
      expect((await verdictsFor(DANA, [card], w)).get(card._id)?.verdict).to.equal('visible')
      expect((await verdictsFor(CAROL, [card], w)).get(card._id)?.verdict).to.equal('hidden')
    })

    it("another person's steps never reach a reader who sees the answer", async () => {
      const a = answer('R says.', { reasoning: [{ content: 'thinking' }], parts: [{ type: 'tool_call', resultSummary: 'step' }, { type: 'text', content: 'R says.' }] }, null)
      expect(JSON.stringify(withoutSteps(a))).to.not.include('thinking').and.not.include('step')
    })

    it("says another person's answer lost its steps when it did, and only then", () => {
      const steps = answer('R says.', { reasoning: [{ content: 'thinking' }], parts: [{ type: 'tool_call', resultSummary: 'step' }, { type: 'text', content: 'R says.' }] }, null)
      expect(withoutSteps(steps)).to.include({ activityWithheld: true })
      expect(withoutSteps(answer('R says.', { tools: [{ toolName: 'read' }] }, null))).to.include({ activityWithheld: true })
      const plain = answer('R says.', { reasoning: [], tools: [] }, null)
      expect(withoutSteps(plain)).to.not.have.property('activityWithheld')
      // Cut already by the per-record view, which said so: it still says so.
      expect(withoutSteps({ ...plain, activityWithheld: true })).to.include({ activityWithheld: true })
      // Cut already by the per-record view, which did not say so (OSS #6619's cut): the row as stored still does.
      expect(withoutSteps(plain, steps)).to.include({ activityWithheld: true })
      expect(withoutSteps(plain, plain)).to.not.have.property('activityWithheld')
      expect(withoutSteps(question('What does R say?'))).to.not.have.property('activityWithheld')
    })

    it("keeps the answer's words alone: what the run said before and between its steps is a step too", () => {
      const said = { type: 'text', content: 'I will look in the private plan.' }
      const step = { type: 'tool_call', toolCallId: 'c1', toolName: 'knowledgegraph__search' }
      const final = { type: 'text', content: 'R says.', isFinal: true }
      const partsOf = (parts: unknown[]) => (withoutSteps(answer('R says.', { parts }, null)) as { parts: unknown[] }).parts
      expect(partsOf([said, step, said, step, final])).to.deep.equal([final])
      // None marked, from before the mark: its text stays, its steps never do.
      expect(partsOf([step, { type: 'text', content: 'R says.' }])).to.deep.equal([{ type: 'text', content: 'R says.' }])
    })

    describe("a call waiting on its asker's approval card", () => {
      const ARGUMENT = 'TITLE-FROM-THE-BOARD-DECK'
      const EXPIRES = 1_900_000_000_000
      const waiting = (over: Record<string, unknown> = {}, approval: Record<string, unknown> = {}) => ({
        type: 'tool_call',
        toolCallId: 'call-1',
        toolName: 'mcp_jira_create_issue',
        args: JSON.stringify({ title: ARGUMENT }),
        resultPreview: `Waiting for your approval: ${ARGUMENT}`,
        status: 'awaiting_approval',
        approval: {
          approvalId: 'ap-1',
          instanceId: 'inst-1',
          serverName: 'Jira',
          toolName: 'create_issue',
          toolTitle: 'Create an issue',
          kind: 'write',
          readOnly: false,
          canRemember: true,
          expiresAt: EXPIRES,
          arguments: { title: ARGUMENT },
          ...approval,
        },
        ...over,
      })
      const STUB = {
        type: 'tool_call',
        toolCallId: 'call-1',
        stub: true,
        status: 'awaiting_approval',
        approval: { approvalId: 'ap-1', serverName: 'Jira', toolName: 'create_issue', toolTitle: 'Create an issue', expiresAt: EXPIRES },
      }
      const withParts = (...parts: unknown[]) =>
        answer('I will file it.\n\nWaiting for your approval to run create_issue on Jira.', { parts: [...parts, { type: 'text', content: 'I will file it.' }] }, null)

      it('reaches a reader of the answer as its tool, server and expiry, and nothing of the call', () => {
        const seen = withoutSteps(withParts(waiting())) as { parts: unknown[] }
        expect(seen.parts).to.deep.equal([STUB, { type: 'text', content: 'I will file it.' }])
        expect(JSON.stringify(seen.parts)).to.not.include(ARGUMENT).and.not.include('inst-1')
      })

      it("a sub-agent's card reaches them the same way, without the sub-agent's steps", () => {
        const sub = { type: 'sub_agent', runId: 'sub-1', roleName: 'filer', parts: [{ type: 'text', content: 'SUB-STEP' }, waiting()] }
        const seen = withoutSteps(withParts(sub)) as { parts: unknown[] }
        expect(seen.parts).to.deep.equal([STUB, { type: 'text', content: 'I will file it.' }])
        expect(JSON.stringify(seen.parts)).to.not.include('SUB-STEP').and.not.include('filer')
      })

      it('a restricted card reaches them without where it would send or what', () => {
        const restricted = waiting({}, { restricted: true, hosts: [{ host: 'kq7.example', unicode: 'kq7.example' }], argumentsPreview: ARGUMENT })
        const seen = withoutSteps(withParts(restricted)) as { parts: unknown[] }
        expect(seen.parts).to.deep.equal([STUB, { type: 'text', content: 'I will file it.' }])
        expect(JSON.stringify(seen.parts)).to.not.include('kq7').and.not.include(ARGUMENT)
      })

      it('a call settled on the reply that carried the turn on leaves nothing: the card’s own row says how it went', () => {
        for (const over of [
          { status: 'completed', approvalAnswer: 'allowed', approved: true },
          { status: 'blocked', approvalAnswer: 'declined' },
        ]) {
          const seen = withoutSteps(withParts(waiting(over))) as { parts: unknown[] }
          expect(seen.parts, JSON.stringify(over)).to.deep.equal([{ type: 'text', content: 'I will file it.' }])
        }
      })

      it('how the card stands comes from its row’s mark, or from its expiry as of now, with nothing written', () => {
        const at = new Date(EXPIRES - 60_000)
        for (const [approvalAnswered, now, status] of [
          [{ decision: 'approved', ran: true, at }, EXPIRES - 1, 'approved'],
          [{ decision: 'approved', ran: false, at }, EXPIRES - 1, 'not_run'],
          [{ decision: 'denied', ran: false, at }, EXPIRES + 1, 'denied'],
          [undefined, EXPIRES + 1, 'expired'],
          [undefined, EXPIRES - 1, 'awaiting_approval'],
        ] as const) {
          const row = { ...withParts(waiting()), ...(approvalAnswered && { approvalAnswered }) }
          const seen = withoutSteps(row, row, now) as { parts: Array<Record<string, unknown>> }
          expect(seen.parts[0], status).to.deep.equal({ ...STUB, status })
        }
      })

      describe('the line its run closes with, which speaks to its asker alone', () => {
        type Row = ReaderRow & Record<string, unknown>
        const LINE = 'Waiting for your approval to run create_issue on Jira.'
        const OWN = 'I will file it.'
        const at = new Date(EXPIRES - 60_000)
        /** Dana's answer that stopped on a card, as the stream stores it: its text, then the line. */
        const stopped = (content = `${OWN}\n\n${LINE}`, over: Row = {}, parts: unknown[] = [waiting()]) => {
          const all = [{ type: 'text', content: 'Let me look.' }, ...parts, { type: 'text', content, isFinal: true }]
          const row = answer(content, { parts: all, ...over }, { pub: true })
          row.provenance = label({ pub: true }, String(row.labelVer), labelContentHash(content, all))
          return row
        }
        const seenBy = (row: Row) => withoutSteps(row) as Row
        const APPROVED = { approvalAnswered: { decision: 'approved', ran: true, at } }

        it('reaches no reader of the answer, in its text or in its parts; what it said of its own does', () => {
          const seen = seenBy(stopped())
          expect(seen.content).to.equal(OWN)
          expect(seen.parts).to.deep.equal([STUB, { type: 'text', content: OWN, isFinal: true }])
          const alone = seenBy(stopped(LINE))
          expect([alone.content, alone.parts]).to.deep.equal(['', [STUB]])
        })

        it('waiting, answered, expired or a sub-agent’s, and in a fork, whose copy of the card is settled', () => {
          const sub = { type: 'sub_agent', runId: 'sub-1', parts: [waiting()] }
          const settled = waiting({ status: 'blocked', approvalAnswer: 'expired' })
          for (const [name, row] of [
            ['answered', stopped(LINE, APPROVED)],
            ['expired', stopped(LINE, {}, [waiting({}, { expiresAt: 1 })])],
            ['a sub-agent’s', stopped(LINE, {}, [sub])],
            ['a fork’s', stopped(LINE, {}, [settled])],
            ['a fork’s, of a sub-agent’s', stopped(LINE, {}, [{ ...sub, parts: [settled] }])],
            ['with a file after it', stopped(`${LINE}\n\n::artifact[a.csv](held:a)`)],
            ['with no transcript to say whether there was a card', { ...stopped(LINE), parts: undefined }],
          ] as const) {
            expect(JSON.stringify(seenBy(row)), name).to.not.include('Waiting for your approval')
          }
          expect(seenBy(stopped(`${OWN}\n\n${LINE}\n\n::artifact[a.csv](held:a)`)).content).to.match(/^I will file it\.\n+::artifact/)
        })

        it('is left alone in an answer with no card, and in one that only quotes it', () => {
          const told = `The card says: ${LINE}`
          for (const row of [stopped(LINE, {}, [{ type: 'tool_call', toolCallId: 'c', status: 'completed' }]), stopped(told), answer(`- ${LINE}`, {}, null)]) {
            expect(seenBy(row).content).to.equal(row.content)
          }
        })

        it('its asker keeps it: the app draws the card in its place, and her own next turn starts from it', async () => {
          const a = stopped()
          const w = world([a])
          const perRecordView = async <M extends object>(rows: M[]): Promise<M[]> => rows
          const dana = await readerView(reader(DANA), session, [a], { deps: w.deps, member: true, perRecordView })
          expect(dana.rows[0]).to.include({ content: a.content })
          const carol = await readerView(reader(CAROL), session, [a], { deps: w.deps, member: true, perRecordView })
          expect(carol.rows[0]).to.include({ content: OWN })
          const [own] = await includableRows(reader(DANA), session, [a], { deps: w.deps })
          expect(own).to.include({ content: a.content })
        })

        it("another person's model is never given it: not of an answer it may have, not of a share, not of a shared copy", async () => {
          const given = async (row: Row, who = CAROL, extra: Row = {}) =>
            ((await includableRows(reader(who), session, [row], { deps: world([row]).deps, ...extra })) as Row[])[0]!
          expect((await given(stopped())).content).to.equal(OWN)
          const alone = await given(stopped(LINE))
          expect(alone.content).to.equal('')
          // Nothing of it was given, so it is no parent of the new answer.
          expect(formatPreviousConversations([alone] as never, NO_RECORD_OPTIONS)[0]).to.not.have.any.keys('_ref', '_ver', '_pub')
          const replied = stopped(LINE, {}, [waiting()])
          expect((await given(replied, CAROL, { replyTargetId: String(replied._id) })).content).to.equal('')
          const shared = (row: Row): Row => ({ ...row, consent: { by: DANA, at: T1, ver: row.labelVer, scope: 'everyone' } })
          expect((await given(shared(stopped(`${OWN}\n\n${LINE}`, APPROVED)))).content).to.equal(OWN)
          const copy = { _id: nextId(), sessionId: ROOM, messageType: 'shared_answer', authorUserId: DANA, content: LINE, sharedFrom: { sharedBy: DANA, sharedAt: T1 } }
          expect((await given(copy as Row)).content).to.equal('')
        })

        it('waits while nobody answered the card and it has not expired, whoever asked: a sub-agent too', () => {
          const sub = { type: 'sub_agent', runId: 'sub-1', parts: [{ type: 'sub_agent', runId: 'sub-2', parts: [waiting()] }] }
          expect(waitsForApproval(stopped(), EXPIRES - 1)).to.equal(true)
          expect(waitsForApproval(stopped(LINE, {}, [sub]), EXPIRES - 1)).to.equal(true)
          expect(waitsForApproval(stopped(), EXPIRES), 'expired').to.equal(false)
          for (const answered of [{ decision: 'denied', ran: false, at }, { decision: 'approved', ran: false, at }, { decision: 'approved', ran: true, at }]) {
            expect(waitsForApproval(stopped(LINE, { approvalAnswered: answered }), EXPIRES - 1), JSON.stringify(answered)).to.equal(false)
          }
          expect(waitsForApproval(stopped(LINE, {}, [waiting({ approvalAnswer: 'allowed', status: 'completed' })]), EXPIRES - 1), 'settled').to.equal(false)
          expect(waitsForApproval(answer('R says.')), 'no card').to.equal(false)
        })

        describe('in a share', () => {
          const LOST = { redacted: true, reason: 'no_longer_accessible' }
          /** Dana's answer that stopped on a card, from R, which Bob can't open, and that she shared with everyone. */
          const sharedRow = (content: string, over: Row = {}, parts: unknown[] = [waiting()]): Row => {
            const all = [...parts, { type: 'text', content, isFinal: true }]
            const row = answer(content, { parts: all, ...over }, { direct: { records: [R] } })
            row.provenance = label({ direct: { records: [R] } }, String(row.labelVer), labelContentHash(content, all))
            return { ...row, consent: { by: DANA, at: T1, ver: row.labelVer, scope: 'everyone' } }
          }
          const bobReads = async (row: Row, now = EXPIRES - 1): Promise<Row> => {
            configureVisibility({ sharedText: (text: string) => text.replace(/!\[[^\]]*\]\([^)]*\)/g, '').trim() })
            const w = world([row])
            return (await readerView(reader(BOB), session, [row], { deps: { ...w.deps, now: () => now }, member: true })).rows[0] as Row
          }

          it('shows what the answer said of its own once the card was answered or expired, and never the line', async () => {
            for (const [name, row, now] of [
              ['allowed', sharedRow(`${OWN}\n\n${LINE}`, APPROVED), EXPIRES - 1],
              ['denied', sharedRow(`${OWN}\n\n${LINE}`, { approvalAnswered: { decision: 'denied', ran: false, at } }), EXPIRES - 1],
              ['expired', sharedRow(`${OWN}\n\n${LINE}`), EXPIRES + 1],
            ] as const) {
              const seen = await bobReads(row, now)
              expect([seen.content, seen.sharedWithYou], name).to.deep.equal([OWN, true])
            }
          })

          it('of an answer with nothing else to show reads as any answer hidden from them: the line alone, a card that waits, a question card, a picture', async () => {
            for (const [name, row, now] of [
              ['the line alone, waiting', sharedRow(LINE), EXPIRES - 1],
              ['the line alone, expired', sharedRow(LINE), EXPIRES + 1],
              ['the line alone, allowed', sharedRow(LINE, APPROVED), EXPIRES - 1],
              ['words of its own while it waits', sharedRow(`${OWN}\n\n${LINE}`), EXPIRES - 1],
              ['a question card', sharedRow('', {}, [{ type: 'tool_call', toolCallId: 'q', toolName: 'ask_user_question', status: 'completed' }]), EXPIRES - 1],
              ['a picture alone', sharedRow('![chart](held-image:x)', {}, []), EXPIRES - 1],
            ] as const) {
              const seen = await bobReads(row, now)
              // Not Bob's answer: what it used is not his to open.
              expect(seen.answerHidden, name).to.deep.equal({ redacted: true, reason: 'no_access' })
              expect(seen, name).to.not.have.any.keys('sharedWithYou', 'consent')
              expect(JSON.stringify(seen), name).to.not.include('Waiting for your approval').and.not.include(OWN).and.not.include('create_issue')
            }
          })

          it('its model is given nothing of one that waits', async () => {
            const row = sharedRow(`${OWN}\n\n${LINE}`)
            const given = async (now: number, over: Row = {}) =>
              ((await includableRows(reader(BOB), session, [{ ...row, ...over }], { deps: { ...world([row]).deps, now: () => now } })) as Row[])[0]!
            expect((await given(EXPIRES - 1)).content).to.equal('')
            expect((await given(EXPIRES + 1)).content).to.equal(OWN)
            expect((await given(EXPIRES - 1, APPROVED)).content).to.equal(OWN)
          })

          it('a message made of one before it had nothing to share is hidden from others, and shows its sharer no such line', async () => {
            const copy = { _id: nextId(), sessionId: ROOM, messageType: 'shared_answer', authorUserId: DANA, requestedBy: DANA, content: LINE, sharedQuestion: 'File it?', sharedFrom: { sharedBy: DANA, sharedAt: T1 } } as Row
            const w = world([copy])
            const read = async (who: string) => (await readerView(reader(who), session, [copy], { deps: w.deps, member: true })).rows[0] as Row
            const bob = await read(BOB)
            expect(bob.answerHidden).to.deep.equal(LOST)
            expect(bob.sharedQuestion).to.equal('')
            const dana = await read(DANA)
            expect([dana.content, dana.answerHidden]).to.deep.equal(['', undefined])
            expect(JSON.stringify([bob, dana])).to.not.include('Waiting for your approval')
          })
        })
      })

      it('a card without a tool, server or expiry, or another call, leaves nothing', () => {
        const noServer = waiting({}, { serverName: undefined })
        const noExpiry = waiting({}, { expiresAt: 'soon' })
        const step = { type: 'tool_call', toolCallId: 'call-2', toolName: 'knowledgehub__search', args: ARGUMENT, status: 'completed' }
        for (const part of [noServer, noExpiry, step]) {
          const seen = withoutSteps(withParts(part)) as { parts: unknown[] }
          expect(seen.parts, JSON.stringify(part)).to.deep.equal([{ type: 'text', content: 'I will file it.' }])
        }
      })
    })

    it("a card goes with its turn's answer: hidden from others with it, and its asker's with it", async () => {
      const q = question('What does R3 say?')
      const card = { _id: nextId(), sessionId: ROOM, messageType: 'tool_call', requestedBy: DANA, content: 'card' }
      // A check that ran and found access to R3 gone: the answer hides from Carol, and its card with it. Dana's own
      // goes to the per-record view (as on main), its card with it.
      const a = answer('R3 says.', {}, { direct: { records: ['rec-R3'] } })
      const w = world([q, card, a])
      const carol = await verdictsFor(CAROL, [q, card, a], w)
      expect(carol.get(String(a._id))?.verdict).to.equal('hidden')
      expect(carol.get(card._id)?.verdict).to.equal('hidden')
      const dana = await verdictsFor(DANA, [q, card, a], w)
      expect(dana.get(String(a._id))?.verdict).to.equal('visible')
      expect(dana.get(card._id)?.verdict).to.equal('visible')
    })
  })

  describe('the verdict store', () => {
    const epochs = (value: { n: number }): EpochSource => ({
      values: async (keys) => keys.map(() => String(value.n)),
    })

    it('a second read is served from the store, and a permission change asks again', async () => {
      const a = answer('R says.', {}, { direct: { records: [R] } })
      const counter = { n: 1 }
      const w = world([a], { epochs: epochs(counter) })
      await verdictsFor(CAROL, [a], w)
      await verdictsFor(CAROL, [a], w)
      expect(w.asked).to.have.length(1)
      counter.n = 2
      await verdictsFor(CAROL, [a], w)
      expect(w.asked).to.have.length(2)
    })

    it('epochs that cannot be read store and serve nothing', async () => {
      const a = answer('R says.', {}, { direct: { records: [R] } })
      const w = world([a], { epochs: { values: () => Promise.reject(new Error('down')) } })
      await verdictsFor(CAROL, [a], w)
      await verdictsFor(CAROL, [a], w)
      expect(w.asked).to.have.length(2)
    })

    it('a verdict is never served for text that changed behind its version', async () => {
      const a = answer('R says.', {}, { pub: true })
      const counter = { n: 1 }
      const w = world([a], { epochs: epochs(counter) })
      expect((await verdictsFor(BOB, [a], w)).get(String(a._id))?.verdict).to.equal('visible')
      const changed = { ...a, content: 'Something else.' }
      w.store.set(String(a._id), changed)
      expect((await verdictsFor(BOB, [changed], w)).get(String(a._id))?.verdict).to.equal('hidden')
    })

    it("an agent rule a read with no request behind it could not settle is settled again for a read that can", async () => {
      // Dana's answer, read by Carol: the asker's own answer passes an unsettled check anyway.
      const a = answer('The agent found three themes.', {}, { direct: { agents: [{ key: 'agent-k', kind: 'config' }] } })
      const w = world([a], { epochs: epochs({ n: 1 }) })
      // As the edition wires it: the agent check calls out as the reader, so a read with no request behind it cannot say.
      w.deps.canUseAgent = async (who, key) => (who.identity === undefined ? undefined : key === 'agent-k')
      const background = await visibleRows(reader(CAROL), session, [a], { deps: w.deps, member: true })
      expect(background.get(String(a._id))?.verdict).to.equal('unchecked')
      const asCaller = await visibleRows({ ...reader(CAROL), identity: { userId: CAROL } }, session, [a], { deps: w.deps, member: true })
      expect(asCaller.get(String(a._id))?.verdict).to.equal('visible')
    })
  })

  describe('a share or its end shows on the very next read: a stored verdict is keyed by what is stored', () => {
    const CANARY = 'HELIOTROPE-S-7731'
    const storing = (): EpochSource => ({ values: async (keys) => keys.map(() => '1') })
    type Row = ReaderRow & Record<string, unknown>

    /** A stored row as the detail read hands it to the check: the views took its share and label fields, and its place. */
    const asDetailShows = (row: Row): Row => {
      const shown = { ...row }
      for (const field of ['consent', 'consentTo', 'shareRequests', 'provenance', 'labelHistory', 'sessionId', 'orgId', 'seq', 'changeRev']) {
        delete shown[field]
      }
      return shown
    }
    const SHAPES: Array<[string, (row: Row) => Row]> = [
      ['rows passed as stored, as the feed passes them', (row) => ({ ...row })],
      ['rows passed as the detail read reshapes them', asDetailShows],
    ]

    /** What a share route writes on the stored row; `audience` moves the chat's audience epoch on, as the routes do. */
    const storeShare = (
      w: World,
      row: Row,
      share: { consent?: Record<string, unknown>; consentTo?: unknown[] },
      { audience = false }: { audience?: boolean } = {},
    ): Row => {
      const rest = { ...row }
      delete rest.consent
      delete rest.consentTo
      const next: Row = { ...rest, ...share }
      w.store.set(String(row._id), next)
      if (audience) w.audience.set(ROOM, (w.audience.get(ROOM) ?? 0) + 1)
      return next
    }

    const verdictOf = async (who: string, rows: Row[], w: World, id: unknown) => (await verdictsFor(who, rows, w)).get(String(id))

    for (const [shape, pass] of SHAPES) {
      describe(shape, () => {
        it("Stop sharing hides the answer from Bob on his next read, even if the chat's audience epoch did not move", async () => {
          const a = answer(`${CANARY} R says.`, {}, { direct: { records: [R] } })
          a.consent = { by: DANA, at: T1, ver: a.labelVer, scope: 'everyone' }
          const w = world([a], { epochs: storing() })
          expect((await verdictOf(BOB, [pass(a)], w, a._id))?.verdict).to.equal('consented')
          const stopped = storeShare(w, a, {})
          expect(await verdictOf(BOB, [pass(stopped)], w, a._id)).to.include({ verdict: 'hidden', reason: 'sources' })
        })

        it('Share with everyone shows its text at once to a reader who read it hidden a moment ago', async () => {
          const a = answer(`${CANARY} R says.`, {}, { direct: { records: [R] } })
          const w = world([a], { epochs: storing() })
          expect((await verdictOf(BOB, [pass(a)], w, a._id))?.verdict).to.equal('hidden')
          expect((await verdictOf(PRIYA, [pass(a)], w, a._id))?.verdict).to.equal('hidden')
          const shared = storeShare(w, a, { consent: { by: DANA, at: T2, ver: a.labelVer, scope: 'everyone' } })
          expect((await verdictOf(BOB, [pass(shared)], w, a._id))?.verdict).to.equal('consented')
          expect((await verdictOf(PRIYA, [pass(shared)], w, a._id))?.verdict).to.equal('consented')
        })

        it('a share with Bob by name shows him its text at once, and nobody else', async () => {
          const a = answer(`${CANARY} R says.`, {}, { direct: { records: [R] } })
          const w = world([a], { epochs: storing() })
          expect((await verdictOf(BOB, [pass(a)], w, a._id))?.verdict).to.equal('hidden')
          const shared = storeShare(w, a, {
            consent: { by: DANA, at: T2, ver: a.labelVer, scope: 'people' },
            consentTo: [{ userId: BOB, memberSince: memberSinceOf(session, BOB) }],
          })
          expect((await verdictOf(BOB, [pass(shared)], w, a._id))?.verdict).to.equal('consented')
          expect((await verdictOf(PRIYA, [pass(shared)], w, a._id))?.verdict).to.equal('hidden')
          const stopped = storeShare(w, shared, {})
          expect((await verdictOf(BOB, [pass(stopped)], w, a._id))?.verdict).to.equal('hidden')
        })

        it('who a share with people covers is read from the store: a change of the names alone reaches each of them at once', async () => {
          const a = answer(`${CANARY} R says.`, {}, { direct: { records: [R] } })
          const consent = { by: DANA, at: T2, ver: a.labelVer, scope: 'people' }
          a.consent = consent
          a.consentTo = [{ userId: BOB, memberSince: memberSinceOf(session, BOB) }]
          const w = world([a], { epochs: storing() })
          expect((await verdictOf(BOB, [pass(a)], w, a._id))?.verdict).to.equal('consented')
          expect((await verdictOf(PRIYA, [pass(a)], w, a._id))?.verdict).to.equal('hidden')
          const renamed = storeShare(w, a, { consent, consentTo: [{ userId: PRIYA, memberSince: memberSinceOf(session, PRIYA) }] })
          expect((await verdictOf(BOB, [pass(renamed)], w, a._id))?.verdict).to.equal('hidden')
          expect((await verdictOf(PRIYA, [pass(renamed)], w, a._id))?.verdict).to.equal('consented')
        })

        it("Carol's answer built on Dana's shared answer hides from Bob at once when Dana stops sharing", async () => {
          const a1 = answer(`${CANARY} R says.`, {}, { direct: { records: [R] } })
          a1.consent = { by: DANA, at: T1, ver: a1.labelVer, scope: 'everyone' }
          const t1 = answer('A two-line summary of it.', {}, { parents: [{ id: a1._id, ver: a1.labelVer, mode: 'text' }] }, CAROL)
          const w = world([a1, t1], { epochs: storing() })
          const before = await verdictsFor(BOB, [pass(a1), pass(t1)], w)
          expect(before.get(String(a1._id))?.verdict).to.equal('consented')
          expect(before.get(String(t1._id))?.verdict).to.equal('visible')
          const stopped = storeShare(w, a1, {}, { audience: true })
          const after = await verdictsFor(BOB, [pass(stopped), pass(t1)], w)
          expect(after.get(String(a1._id))?.verdict).to.equal('hidden')
          expect(after.get(String(t1._id))).to.include({ verdict: 'hidden', reason: 'parent' })
        })

        it('an answer built on a shared copy hides at once when the copy is removed', async () => {
          const copy: Row = { _id: nextId(), sessionId: ROOM, orgId: ORG, messageType: 'shared_answer', authorUserId: DANA, requestedBy: DANA, content: `${CANARY} shared.` }
          const t2 = answer('Built on the copy.', {}, { parents: [{ id: copy._id, ver: 'legacy', mode: 'text' }] }, CAROL)
          const w = world([copy, t2], { epochs: storing() })
          expect((await verdictOf(BOB, [pass(copy), pass(t2)], w, t2._id))?.verdict).to.equal('visible')
          // A removed copy leaves the page; the removal moves the chat's audience epoch on.
          w.store.set(String(copy._id), { ...copy, content: '', removedAt: T2 })
          w.audience.set(ROOM, (w.audience.get(ROOM) ?? 0) + 1)
          expect(await verdictOf(BOB, [pass(t2)], w, t2._id)).to.include({ verdict: 'hidden', reason: 'parent' })
        })

        it('while nothing changes, the next read is served from the store and asks nothing again', async () => {
          const a = answer(`${CANARY} R says.`, {}, { direct: { records: [R] } })
          a.consent = { by: DANA, at: T1, ver: a.labelVer, scope: 'everyone' }
          const w = world([a], { epochs: storing() })
          expect((await verdictOf(BOB, [pass(a)], w, a._id))?.verdict).to.equal('consented')
          expect((await verdictOf(BOB, [pass(a)], w, a._id))?.verdict).to.equal('consented')
          expect(w.asked).to.have.length(1)
        })
      })
    }

    it("an error shown to others as a fixed line is keyed by its stored text, not the line", async () => {
      const failed = answer('R was unreachable.', { messageType: 'error' }, { pub: true })
      const w = world([failed], { epochs: storing() })
      const shown = { ...asDetailShows(failed), content: "This question couldn't be answered. Only the person who asked can see why." }
      expect((await verdictOf(BOB, [shown], w, failed._id))?.verdict).to.equal('visible')
      // The stored text changed behind its version: the label no longer vouches for it.
      w.store.set(String(failed._id), { ...failed, content: `${CANARY} R says the budget is 4.2M.` })
      expect(await verdictOf(BOB, [shown], w, failed._id)).to.include({ verdict: 'hidden', reason: 'label_stale' })
    })

    it('readerView after Stop sharing: Bob gets the fixed hidden view, never the text', async () => {
      const a = answer(`${CANARY} R says.`, {}, { direct: { records: [R] } })
      a.consent = { by: DANA, at: T1, ver: a.labelVer, scope: 'everyone' }
      const w = world([a], { epochs: storing() })
      // The shared text as the app gives it, so a share that still held would carry the canary.
      configureVisibility({ sharedText: (text) => text })
      const perRecordView = async <M extends object>(rows: M[]): Promise<M[]> => rows
      const read = async (row: Row) =>
        (await readerView(reader(BOB), session, [asDetailShows(row)], { deps: w.deps, member: true, perRecordView })).rows[0]
      expect(JSON.stringify(await read(a))).to.include(CANARY)
      const stopped = storeShare(w, a, {}, { audience: true })
      const after = await read(stopped)
      expect(JSON.stringify(after)).to.not.include(CANARY)
      // Not his answer: he is told it used what he can't open, as anyone it is not shared with.
      expect(after).to.deep.include({ content: "You can't see this answer. It used content you don't have access to." })
    })

    it("a chat audience epoch that cannot be read stores and serves nothing", async () => {
      const a = answer(`${CANARY} R says.`, {}, { direct: { records: [R] } })
      a.consent = { by: DANA, at: T1, ver: a.labelVer, scope: 'everyone' }
      const w = world([a], { epochs: storing() })
      ;(w.deps as Record<string, unknown>).audiences = () => Promise.reject(new Error('down'))
      await verdictOf(BOB, [asDetailShows(a)], w, a._id)
      const stopped = storeShare(w, a, {})
      expect((await verdictOf(BOB, [asDetailShows(stopped)], w, a._id))?.verdict).to.equal('hidden')
      expect(w.asked).to.have.length(2)
    })

    it('rows with no answer among them read no epoch, no audience epoch and no label', async () => {
      const epochReads: string[][] = []
      const w = world([], { epochs: { values: async (keys) => (epochReads.push([...keys]), keys.map(() => '1')) } })
      let audienceReads = 0
      ;(w.deps as Record<string, unknown>).audiences = async () => ((audienceReads += 1), new Map())
      const rows = [question('What does R say?'), question('Thanks.', CAROL), { ...question('FYI'), messageType: 'note' }]
      const verdicts = await verdictsFor(BOB, rows, w)
      expect([...verdicts.values()].map((v) => v.verdict)).to.deep.equal(['visible', 'visible', 'visible'])
      expect({ epochs: epochReads.length, audiences: audienceReads, labels: w.labelReads.length }).to.deep.equal({ epochs: 0, audiences: 0, labels: 0 })
    })

    it('with epochs but no audience reader wired, nothing is stored: every read asks again', async () => {
      const a = answer(`${CANARY} R says.`, {}, { direct: { records: [R] } })
      const w = world([a], { epochs: storing() })
      delete (w.deps as Record<string, unknown>).audiences
      await verdictOf(BOB, [a], w, a._id)
      await verdictOf(BOB, [a], w, a._id)
      expect(w.asked).to.have.length(2)
    })

    it('the stored label fields are read once per check: the key and the judge share the read', async () => {
      const a = answer(`${CANARY} R says.`, {}, { direct: { records: [R] } })
      const w = world([a], { epochs: storing() })
      await verdictOf(BOB, [asDetailShows(a)], w, a._id)
      expect(w.labelReads.filter((ids) => ids.includes(String(a._id)))).to.have.length(1)
      w.labelReads.length = 0
      await verdictOf(BOB, [asDetailShows(a)], w, a._id)
      expect(w.labelReads.filter((ids) => ids.includes(String(a._id))).length).to.be.at.most(1)
      expect(w.asked).to.have.length(1)
    })
  })

  describe("a question that answers a card is judged with the card, and the card follows its own run's answer", () => {
    const CARD_TEXT = 'Which figure from the board deck should lead: CANARY-R-4.2M or 3.9M?'
    const SELECTIONS = `User selections:\n1. "${CARD_TEXT}" → CANARY-R-4.2M`
    const WITHHELD_TEXT = 'Answered a question from the assistant.'
    // To anyone but its author: still a card's answer, so it joins her question's turn, and the card (to who may see it)
    // reads as answered, with nothing of what was picked.
    const PICKS_WITHHELD = `User selections:\n${WITHHELD_TEXT}`
    // An approval card's answer, to anyone but its author: it still opens as one, with no word of the decision.
    const APPROVAL_WITHHELD = `Tool approval:\n${WITHHELD_TEXT}`
    type Row = ReaderRow & Record<string, unknown>
    const perRecordView = async <M extends object>(rows: M[]): Promise<M[]> => rows

    /** Dana's run that read R and stopped on a card (run-1), her answer to the card, and the run it resumed (run-2). */
    const cardTurn = () => {
      const asked: Row = { ...question('@assistant which figure should lead the deck?'), runId: 'run-1' }
      const card: Row = {
        _id: nextId(),
        sessionId: ROOM,
        orgId: ORG,
        messageType: 'tool_call',
        requestedBy: DANA,
        runId: 'run-1',
        inReplyTo: asked._id,
        content: '',
        tools: [{ toolName: 'ask_user_question', toolResult: { questions: [{ question: CARD_TEXT }] } }],
      }
      const waiting = answer('', { runId: 'run-1', inReplyTo: asked._id, status: 'waiting_input' }, { direct: { records: [R] } })
      const reply: Row = { ...question(SELECTIONS), runId: 'run-2', answersCard: card._id }
      const resumed = answer('It leads with the larger figure.', { runId: 'run-2', inReplyTo: reply._id }, { direct: { records: [R] } })
      return { asked, card, waiting, reply, resumed, rows: [asked, card, waiting, reply, resumed] }
    }
    const view = async (who: string, rows: Row[], w: World) =>
      (await readerView(reader(who), session, rows, { deps: w.deps, member: true, perRecordView })).rows as Row[]
    const byId = (rows: Row[], id: unknown) => rows.find((r) => String(r._id) === String(id)) as Row

    it("the structured answers Dana's reply carries (a non-record option, her own words) reach only her, labels on or off", async () => {
      const t = cardTurn()
      const answers = [{ questionUuid: 'q-1', optionIds: ['__something_else__'], text: 'CANARY-R-TYPED the private figure' }]
      const reply: Row = { ...t.reply, answers }
      const rows = t.rows.map((r) => (r === t.reply ? reply : r))
      for (const labelled of [true, false]) {
        const w = world(rows)
        const deps = labelled ? w.deps : { ...w.deps, labelRule: async () => false }
        // Labels off, the legacy turn read finds no store here and waits out the read's deadline: keep that short.
        const read = async (who: string) =>
          (await readerView(reader(who), session, rows, { deps, member: true, perRecordView, timeoutMs: 50 })).rows as Row[]
        for (const who of [BOB, CAROL]) {
          const got = byId(await read(who), reply._id)
          expect(got.content, `${who} labelled=${labelled}`).to.equal(PICKS_WITHHELD)
          expect(got, `${who} labelled=${labelled}`).to.not.have.property('answers')
          expect(JSON.stringify(got)).to.not.include('CANARY-R')
        }
        expect(byId(await read(DANA), reply._id).answers, `labelled=${labelled}`).to.deep.equal(answers)
      }
    })

    it("Bob, who can't read the card, and Carol, who can, get only that Dana answered it, in the form that joins her question's turn; Dana gets it whole", async () => {
      const t = cardTurn()
      const w = world(t.rows)
      const bob = await view(BOB, t.rows, w)
      expect(byId(bob, t.reply._id).content).to.equal(PICKS_WITHHELD)
      expect(byId(bob, t.card._id)).to.include({ messageType: 'tool_call' }).and.to.have.property('answerHidden')
      expect(JSON.stringify(bob)).to.not.include('CANARY-R')
      const carol = await view(CAROL, t.rows, w)
      expect(byId(carol, t.reply._id).content).to.equal(PICKS_WITHHELD)
      expect(JSON.stringify(byId(carol, t.reply._id))).to.not.include('CANARY-R')
      expect(byId(await view(DANA, t.rows, w), t.reply._id).content).to.equal(SELECTIONS)
    })

    /** Dana's run that stopped on an approval card in its answer, her decision as the app stores it (no card bound), and the run it carried on. */
    const approvalTurn = (decision = 'Tool approval: allow') => {
      const asked: Row = { ...question('@assistant file the login bug'), runId: 'run-1' }
      const holder = answer('I will file it.', { runId: 'run-1', inReplyTo: asked._id }, { direct: { records: [R] } })
      const decided: Row = { ...question(decision), runId: 'run-2' }
      const resumed = answer('Filed as OPS-7.', { runId: 'run-2', inReplyTo: asked._id }, { direct: { records: [R] } })
      return { asked, holder, decided, resumed, rows: [asked, holder, decided, resumed] }
    }

    it("Dana's decision on an approval card, stored bound to no card: nobody else reads it, and no one else's model gets it", async () => {
      const t = approvalTurn()
      const w = world(t.rows)
      // Carol may read the answer the card is in, Bob may not: both get the form the app joins to the card's row, with
      // the decision taken out. For Bob that row is hidden, so the room reads as it did before the answer.
      for (const who of [CAROL, BOB]) {
        const got = byId(await view(who, t.rows, w), t.decided._id)
        expect(got.content, who).to.equal(APPROVAL_WITHHELD)
        expect(JSON.stringify(got), who).to.not.include('allow')
        const models = (await includableRows(reader(who), session, t.rows, { deps: w.deps })) as Row[]
        expect(byId(models, t.decided._id).content, `${who}'s model`).to.equal(WITHHELD_TEXT)
      }
      expect(byId(await view(DANA, t.rows, w), t.decided._id).content).to.equal('Tool approval: allow')
      const danas = (await includableRows(reader(DANA), session, t.rows, { deps: w.deps })) as Row[]
      expect(byId(danas, t.decided._id).content).to.equal('Tool approval: allow')
    })

    it('the same for a deny with space before it, read alone on a feed page, or bound to a card by a resume', async () => {
      const t = approvalTurn('  Tool approval: deny')
      const w = world(t.rows)
      for (const who of [CAROL, BOB]) {
        const got = byId(await view(who, [t.decided], w), t.decided._id)
        expect(got.content, who).to.equal(APPROVAL_WITHHELD)
        expect(JSON.stringify(got), who).to.not.include('deny')
      }
      // A request can name a question card as what it resumes and still send an approval's text: it reads the same.
      const c = cardTurn()
      const bound: Row = { ...c.reply, content: 'Tool approval: allow' }
      const rows = [c.asked, c.card, c.waiting, bound, c.resumed]
      const cw = world(rows)
      for (const who of [CAROL, BOB]) {
        expect(byId(await view(who, rows, cw), bound._id).content, who).to.equal(APPROVAL_WITHHELD)
      }
      expect(byId(await view(DANA, rows, cw), bound._id).content).to.equal('Tool approval: allow')
    })

    it("Dana's answers to cards, read with no id, reach no one else's model either: only that each was answered", async () => {
      const t = cardTurn()
      const picks: Row = { ...t.reply }
      const decided: Row = { ...question('Tool approval: allow') }
      delete picks._id
      delete decided._id
      const rows = [t.asked, t.card, t.waiting, picks, decided]
      const w = world(rows)
      for (const who of [BOB, CAROL]) {
        const models = (await includableRows(reader(who), session, rows, { deps: w.deps })) as Row[]
        const idless = models.filter((r) => r.messageType === 'user_query' && r._id === undefined)
        expect(idless.map((r) => r.content), who).to.deep.equal([WITHHELD_TEXT, WITHHELD_TEXT])
      }
      const danas = (await includableRows(reader(DANA), session, rows, { deps: w.deps })) as Row[]
      const hers = danas.filter((r) => r.messageType === 'user_query' && r._id === undefined)
      expect(hers.map((r) => r.content)).to.deep.equal([SELECTIONS, 'Tool approval: allow'])
    })

    it("on the screen too: Dana's answers to cards, read with no id, read to anyone else only as answered", async () => {
      const t = cardTurn()
      const picks: Row = { ...t.reply }
      const decided: Row = { ...question('Tool approval: allow') }
      delete picks._id
      delete decided._id
      const rows = [t.asked, t.card, t.waiting, picks, decided]
      const w = world(rows)
      for (const who of [BOB, CAROL]) {
        const shown = (await view(who, rows, w)).filter((r) => r.messageType === 'user_query' && r._id === undefined)
        expect(shown.map((r) => r.content), who).to.deep.equal([PICKS_WITHHELD, APPROVAL_WITHHELD])
        expect(JSON.stringify(shown), who).to.not.include('CANARY-R')
      }
      const hers = (await view(DANA, rows, w)).filter((r) => r.messageType === 'user_query' && r._id === undefined)
      expect(hers.map((r) => r.content)).to.deep.equal([SELECTIONS, 'Tool approval: allow'])
    })

    it('picks that open with a control character Python strips are still picks: nobody else reads them', async () => {
      const t = cardTurn()
      for (const lead of ['\x1c', '\x1f', '\x85', '\x1e\n ']) {
        // Stored before the card was recorded with it, so only its words say it answers the card.
        const picks: Row = { ...question(`${lead}${SELECTIONS}`), runId: 'run-2' }
        const rows = [t.asked, t.card, t.waiting, picks, t.resumed]
        const w = world(rows)
        for (const who of [BOB, CAROL]) {
          const got = byId(await view(who, rows, w), picks._id)
          expect(got.content, `${who} ${JSON.stringify(lead)}`).to.equal(PICKS_WITHHELD)
          expect(JSON.stringify(got)).to.not.include('CANARY-R')
        }
        expect(byId(await view(DANA, rows, w), picks._id).content).to.equal(`${lead}${SELECTIONS}`)
      }
    })

    it("a question Dana typed that only opens like an approval's answer is her own words: everyone reads it, and so does their model", async () => {
      const t = approvalTurn()
      for (const typed of ['Tool approval: who signs off on the Q3 plan?', 'Tool approval:allow it only for the sales folder', 'Tool approval: deny\nand say why']) {
        const own: Row = { ...question(typed), runId: 'run-3' }
        const rows = [...t.rows, own]
        const w = world(rows)
        for (const who of [CAROL, BOB]) {
          expect(byId(await view(who, rows, w), own._id).content, `${who}: ${typed}`).to.equal(typed)
          const models = (await includableRows(reader(who), session, rows, { deps: w.deps })) as Row[]
          expect(byId(models, own._id).content, `${who}'s model: ${typed}`).to.equal(typed)
        }
      }
      // The app's own answers still read as answered, whatever space Python strips around the decision.
      for (const decision of ['Tool approval: allow', 'Tool approval:deny', '\x1cTool approval:  allow \n']) {
        const d = approvalTurn(decision)
        const w = world(d.rows)
        expect(byId(await view(CAROL, d.rows, w), d.decided._id).content, JSON.stringify(decision)).to.equal(APPROVAL_WITHHELD)
      }
    })

    it("names none of Dana's runs to anyone else: not a row's, a rating's or a kept part's; Dana keeps them", async () => {
      const asked: Row = { ...question('@assistant sum up the board deck'), runId: 'run-dana-1' }
      const said: Row = answer(
        'It is about the budget.',
        {
          runId: 'run-dana-1',
          inReplyTo: asked._id,
          sourcesRead: { recordIds: [R], complete: true, callsCounted: true },
          feedback: [{ isHelpful: true, runId: 'run-dana-1', userId: DANA }],
          parts: [
            { type: 'text', content: 'It is about the budget.', isFinal: true, runId: 'run-dana-1' },
            { type: 'job', runId: 'run-dana-sub', parentRunId: 'run-dana-1', taskId: 'task-dana-9' },
          ],
        },
        null,
      )
      // Labelled with the parts it is stored with, as the writer seals it.
      said.provenance = label({ direct: { records: [R] } }, said.labelVer as string, labelContentHash(said.content as string, said.parts as never))
      const rows = [asked, said]
      const w = world(rows)
      for (const who of [CAROL, BOB]) {
        const got = await view(who, rows, w)
        expect(JSON.stringify(got), who).to.not.match(/run-dana|task-dana/)
      }
      const carols = await view(CAROL, rows, w)
      expect(byId(carols, said._id).content, 'Carol still reads the answer').to.equal('It is about the budget.')
      expect(byId(carols, said._id).feedback).to.deep.equal([{ isHelpful: true, userId: DANA }])
      const danas = await view(DANA, rows, w)
      expect(byId(danas, asked._id).runId).to.equal('run-dana-1')
      expect(byId(danas, said._id).runId).to.equal('run-dana-1')
      expect(JSON.stringify(byId(danas, said._id))).to.include('task-dana-9')
    })

    it("Dana's own model, where others read the chat, gets her card whole: its questions go with its run's answer, sealed", async () => {
      // A card carries no label of its own; it goes with the answer of its run, which was written under the rules.
      const t = cardTurn()
      const w = world(t.rows)
      const danas = (await includableRows(reader(DANA), session, [t.asked, t.card, t.waiting], { deps: w.deps })) as Row[]
      expect(byId(danas, t.card._id)).to.not.have.property('_withheld')
      expect(JSON.stringify(byId(danas, t.card._id).tools)).to.include(CARD_TEXT)
      expect(byId(danas, t.waiting._id)).to.include({ _ref: String(t.waiting._id), _ver: t.waiting.labelVer })
    })

    it("a card of a turn from before labels, where others read the chat, goes no further than that turn's answer", async () => {
      const asked: Row = { ...question('@assistant which figure should lead the deck?'), createdAt: T0 }
      const card: Row = { _id: nextId(), sessionId: ROOM, orgId: ORG, messageType: 'tool_call', content: '', createdAt: T0, tools: [{ toolName: 'ask_user_question', toolResult: { questions: [{ question: CARD_TEXT }] } }] }
      // Dana's answer from before labels names R: a run others read is given nothing of it, nor of its card.
      const old: Row = { _id: nextId(), sessionId: ROOM, orgId: ORG, messageType: 'bot_response', content: 'It leads with CANARY-R-4.2M.', referenceData: [{ id: R, recordId: R, name: R }], createdAt: T0 }
      const rows = [asked, card, old]
      const w = world(rows)
      const room = (await includableRows(reader(DANA), session, rows, { deps: w.deps })) as Row[]
      expect(byId(room, card._id)).to.include({ _withheld: true })
      expect(JSON.stringify(byId(room, card._id))).to.not.include(CARD_TEXT)
      const alone = (await includableRows(reader(DANA), { ...session, sharedWith: [] }, rows, { deps: w.deps })) as Row[]
      expect(JSON.stringify(byId(alone, card._id).tools), 'in a chat of her own the card goes whole').to.include(CARD_TEXT)
    })

    it("Bob's model and Carol's get the same line in its place: what Dana picked reaches no one else's model", async () => {
      const t = cardTurn()
      const w = world(t.rows)
      const bobs = (await includableRows(reader(BOB), session, t.rows, { deps: w.deps })) as Row[]
      expect(byId(bobs, t.reply._id).content).to.equal(WITHHELD_TEXT)
      expect(JSON.stringify(bobs)).to.not.include('CANARY-R')
      const carols = (await includableRows(reader(CAROL), session, t.rows, { deps: w.deps })) as Row[]
      expect(byId(carols, t.reply._id).content).to.equal(WITHHELD_TEXT)
      const danas = (await includableRows(reader(DANA), session, t.rows, { deps: w.deps })) as Row[]
      expect(byId(danas, t.reply._id).content).to.equal(SELECTIONS)
    })

    it("a feed page in change order: the card is judged by its own run's answer, never by another turn's", async () => {
      const t = cardTurn()
      // Dana's earlier answer, public, written again after the card: the page holds it and the card, no question between.
      const earlier = answer('Hello, all.', { runId: 'run-0' }, { pub: true })
      const w = world([earlier, ...t.rows])
      const page = [t.card, earlier, t.reply]
      const bob = await verdictsFor(BOB, page, w)
      expect(bob.get(String(earlier._id))?.verdict).to.equal('visible')
      expect(bob.get(String(t.card._id))?.verdict).to.equal('hidden')
      expect(byId(await view(BOB, page, w), t.reply._id).content).to.equal(PICKS_WITHHELD)
      expect((await verdictsFor(CAROL, page, w)).get(String(t.card._id))?.verdict).to.equal('visible')
    })

    it('an answer to a card read without its card (a feed page of one row) is judged by that card, read from the store', async () => {
      const t = cardTurn()
      const w = world(t.rows)
      expect(byId(await view(BOB, [t.reply], w), t.reply._id).content).to.equal(PICKS_WITHHELD)
      expect(byId(await view(CAROL, [t.reply], w), t.reply._id).content).to.equal(PICKS_WITHHELD)
    })

    it("a card whose run left no answer is its asker's alone, and so is what answers it", async () => {
      const t = cardTurn()
      const w = world([t.asked, t.card, t.reply])
      expect((await verdictsFor(CAROL, [t.asked, t.card, t.reply], w)).get(String(t.card._id))?.verdict).to.equal('hidden')
      expect(byId(await view(CAROL, [t.asked, t.card, t.reply], w), t.reply._id).content).to.equal(PICKS_WITHHELD)
      expect(byId(await view(DANA, [t.asked, t.card, t.reply], w), t.reply._id).content).to.equal(SELECTIONS)
    })

    it('an answer to a card stored before the link existed is judged with the card before it; with none read, its author keeps it alone', async () => {
      const t = cardTurn()
      const legacy: Row = { ...t.reply, _id: nextId() }
      delete legacy.answersCard
      const rows = [t.asked, t.card, t.waiting, legacy]
      const w = world(rows)
      expect(byId(await view(BOB, rows, w), legacy._id).content).to.equal(PICKS_WITHHELD)
      expect(byId(await view(CAROL, rows, w), legacy._id).content).to.equal(PICKS_WITHHELD)
      expect(byId(await view(CAROL, [legacy], w), legacy._id).content).to.equal(PICKS_WITHHELD)
      expect(byId(await view(DANA, [legacy], w), legacy._id).content).to.equal(SELECTIONS)
    })

    it("a share of the card's answer shows its text alone, never the card or what answers it", async () => {
      const t = cardTurn()
      t.waiting.consent = { by: DANA, at: T1, ver: t.waiting.labelVer, scope: 'everyone' }
      const w = world(t.rows)
      const bob = await verdictsFor(BOB, t.rows, w)
      expect(bob.get(String(t.waiting._id))?.verdict).to.equal('consented')
      expect(bob.get(String(t.card._id))?.verdict).to.equal('hidden')
      expect(byId(await view(BOB, t.rows, w), t.reply._id).content).to.equal(PICKS_WITHHELD)
    })

    it('words of its author bound to the card in another form read as the line alone, a turn of their own as for her', async () => {
      const t = cardTurn()
      const typed: Row = { ...t.reply, content: 'CANARY-R-4.2M, I think.' }
      const rows = [t.asked, t.card, t.waiting, typed, t.resumed]
      const w = world(rows)
      for (const who of [BOB, CAROL]) {
        const got = byId(await view(who, rows, w), typed._id)
        expect(got.content, who).to.equal(WITHHELD_TEXT)
        expect(JSON.stringify(got), who).to.not.include('CANARY-R')
      }
      expect(byId(await view(DANA, rows, w), typed._id).content).to.equal('CANARY-R-4.2M, I think.')
    })
  })

  describe('a share is for the chat it was given in, never a fork of it', () => {
    const FORK = 'cccccccccccccccccccccccc'
    const THREAD = 'dddddddddddddddddddddddd'
    const fork: ReaderSession = { _id: FORK, orgId: ORG, userId: BOB, sharedWith: [{ userId: ZED, accessLevel: 'read', addedAt: T2 }] }
    const perRecordView = async <M extends object>(rows: M[]): Promise<M[]> => rows
    /** Dana's answer that read R, shared with everyone in the room, and Bob's answer built on its text, copied into his fork. */
    const forked = () => {
      const shared = answer('CANARY-N7 R says revenue grew.', {}, { direct: { records: [R] } })
      shared.consent = { by: DANA, at: T1, ver: shared.labelVer, scope: 'everyone' }
      const copy = answer('Bob: so revenue grew.', { sessionId: FORK }, { parents: [{ id: shared._id, ver: shared.labelVer, mode: 'text' }] }, BOB)
      return { shared, copy }
    }

    it("Zed, in Bob's fork only, does not read Bob's answer built on Dana's shared one", async () => {
      const { shared, copy } = forked()
      const w = world([shared, copy])
      const zed = await visibleRows(reader(ZED), fork, [copy], { deps: w.deps, member: true })
      expect(zed.get(String(copy._id))).to.include({ verdict: 'hidden', reason: 'parent' })
      // In the room the share still covers its members.
      const bobInRoom = await visibleRows(reader(BOB), session, [{ ...copy, sessionId: ROOM }], { deps: w.deps, member: true })
      expect(bobInRoom.get(String(copy._id))?.verdict).to.equal('visible')
    })

    it("a reply in the fork keeps no words of Dana's shared answer for Zed", async () => {
      const { shared } = forked()
      const reply = { ...question('And this?', BOB), sessionId: FORK, replyTo: { messageId: shared._id, kind: 'answer', excerpt: 'CANARY-N7 R says revenue grew.', authorUserId: DANA } }
      const w = world([shared, reply])
      const zed = await readerView(reader(ZED), fork, [reply], { deps: w.deps, member: true, perRecordView })
      expect(JSON.stringify(zed.rows)).to.not.include('CANARY-N7')
      expect((zed.rows[0] as { replyTo: { withheld?: boolean } }).replyTo.withheld).to.equal(true)
    })

    it("Dana's shared answer itself is not shared with the fork's members", async () => {
      const { shared } = forked()
      const w = world([shared])
      expect((await visibleRows(reader(ZED), fork, [shared], { deps: w.deps, member: true })).get(String(shared._id))?.verdict).to.equal('hidden')
    })

    it("a share still covers the room's private threads: Bob's thread answer built on it stays his", async () => {
      const { shared } = forked()
      const own = answer('Bob, privately: revenue grew.', { sessionId: THREAD }, { parents: [{ id: shared._id, ver: shared.labelVer, mode: 'text' }] }, BOB)
      const w = world([shared, own])
      const thread: ReaderSession = { _id: THREAD, orgId: ORG, userId: BOB, parentId: ROOM }
      const bob = await visibleRows(reader(BOB), thread, [own], { deps: w.deps, member: true })
      expect(bob.get(String(own._id))?.verdict).to.equal('visible')
    })

    it("read as the fork will read it, Bob's room answer built on Dana's shared one hides from Bob too", async () => {
      const { shared } = forked()
      const own = answer('Bob: so revenue grew.', {}, { parents: [{ id: shared._id, ver: shared.labelVer, mode: 'text' }] }, BOB)
      const w = world([shared, own])
      const asFork = await visibleRows(reader(BOB), session, [own], { deps: w.deps, member: true, chatsRead: [FORK] })
      expect(asFork.get(String(own._id))).to.include({ verdict: 'hidden', reason: 'parent' })
      const asRoom = await visibleRows(reader(BOB), session, [own], { deps: w.deps, member: true })
      expect(asRoom.get(String(own._id))?.verdict).to.equal('visible')
    })

    it("a verdict judged as another chat's read is never served to a read of the chat itself", async () => {
      const { shared } = forked()
      const own = answer('Bob: so revenue grew.', {}, { parents: [{ id: shared._id, ver: shared.labelVer, mode: 'text' }] }, BOB)
      const w = world([shared, own], { epochs: { values: async (keys) => keys.map(() => '1') } })
      expect((await verdictsFor(BOB, [own], w, { chatsRead: [FORK] })).get(String(own._id))?.verdict).to.equal('hidden')
      expect((await verdictsFor(BOB, [own], w)).get(String(own._id))?.verdict).to.equal('visible')
      expect((await verdictsFor(BOB, [own], w, { chatsRead: [FORK] })).get(String(own._id))?.verdict).to.equal('hidden')
    })
  })

  describe('fullOK', () => {
    it('judges one version of one row for one reader', async () => {
      const a = answer('R says.', {}, { direct: { records: [R] } })
      const w = world([a])
      expect(await fullOK(reader(CAROL), a, String(a.labelVer), { deps: w.deps })).to.equal(true)
      expect(await fullOK(reader(BOB), a, String(a.labelVer), { deps: w.deps })).to.equal(false)
    })
  })

  describe('widenOK: what an asker may share', () => {
    it("Dana may share her answer that read R: she can open it", async () => {
      const a = answer('R says.', {}, { direct: { records: [R] } })
      const w = world([a])
      expect(await widenOK(a, String(a.labelVer), 'everyone', { deps: w.deps })).to.deep.equal({ ok: true })
    })

    it('an answer whose label cannot be relied on cannot be shared', async () => {
      const a = answer('Partly labelled.', {}, { complete: false, incomplete: ['x'] })
      const w = world([a])
      expect(await widenOK(a, String(a.labelVer), 'everyone', { deps: w.deps })).to.include({ ok: false, code: 'SHARE_NOT_WIDENABLE' })
    })

    it('an answer built on one shared only with the asker cannot be shared, at any depth', async () => {
      const carols = answer('R2 says.', {}, { direct: { records: [R2] } }, CAROL)
      carols.consent = { by: CAROL, at: T1, ver: carols.labelVer, scope: 'people' }
      carols.consentTo = [{ userId: BOB, memberSince: memberSinceOf(session, BOB) }]
      const bobs = answer('Building on it.', {}, { parents: [{ id: carols._id, ver: carols.labelVer, mode: 'text' }] }, BOB)
      const w = world([carols, bobs])
      expect(await widenOK(bobs, String(bobs.labelVer), 'everyone', { deps: w.deps })).to.include({ ok: false, code: 'SHARE_NOT_WIDENABLE' })
    })

    it('an answer built on two that share an earlier one is shared: an answer reached twice is no loop', async () => {
      // Dana's answer, Bob's built on it, and Carol's given both: Dana's is reached directly and through Bob's.
      const danas = answer('The board met.', {}, { pub: true })
      const bobs = answer('So it moved.', {}, { parents: [{ id: danas._id, ver: danas.labelVer, mode: 'text' }] }, BOB)
      const carols = answer('Tell them.', {}, {
        parents: [{ id: danas._id, ver: danas.labelVer, mode: 'text' }, { id: bobs._id, ver: bobs.labelVer, mode: 'text' }],
      }, CAROL)
      const w = world([danas, bobs, carols])
      expect(await widenOK(carols, String(carols.labelVer), 'everyone', { deps: w.deps })).to.deep.equal({ ok: true })
    })

    it('a label that names its own row as an earlier one is still refused', async () => {
      const loop = answer('Round.', {}, {})
      ;(loop.provenance as { parents: unknown[] }).parents = [{ id: loop._id, ver: loop.labelVer, mode: 'text' }]
      const w = world([loop])
      expect(await widenOK(loop, String(loop.labelVer), 'everyone', { deps: w.deps })).to.include({ ok: false, code: 'SHARE_NOT_WIDENABLE' })
    })

    it('a parent shared with everyone in this chat lets a follow-up be shared in the chat, never outside it', async () => {
      const a1 = answer('R says.', {}, { direct: { records: [R] } }, CAROL)
      a1.consent = { by: CAROL, at: T1, ver: a1.labelVer, scope: 'everyone' }
      const bobs = answer('Building on it.', {}, { parents: [{ id: a1._id, ver: a1.labelVer, mode: 'text' }] }, BOB)
      const w = world([a1, bobs])
      expect((await widenOK(bobs, String(bobs.labelVer), 'everyone', { deps: w.deps })).ok).to.equal(true)
      expect(await widenOK(bobs, String(bobs.labelVer), 'outside', { deps: w.deps })).to.include({ ok: false, code: 'SHARE_NOT_WIDENABLE' })
    })

    it("a service agent's answer, or one built on it, is shared only with the people who can use the agent, and by its users alone", async () => {
      const sa = answer('From the agent.', {}, { direct: { agents: [{ key: 'svc', kind: 'service' }], saVrids: ['v1'] }, tagset: 2 })
      const t1 = answer('Building on it.', {}, { parents: [{ id: sa._id, ver: sa.labelVer, mode: 'text' }], tagset: 2 })
      const w = world([sa, t1], { agents: { svc: [DANA] }, service: ['svc'] })
      const limited = { ok: true, limitedTo: ['svc'], serviceWork: ['svc'] }
      expect(await widenOK(sa, String(sa.labelVer), 'everyone', { deps: w.deps })).to.deep.equal(limited)
      expect(await widenOK(t1, String(t1.labelVer), 'everyone', { deps: w.deps })).to.deep.equal(limited)
      // One who can't use the agent can't share it.
      const cannot = world([sa, t1], { service: ['svc'] })
      expect(await widenOK(sa, String(sa.labelVer), 'everyone', { deps: cannot.deps })).to.include({ code: 'SHARE_NOT_WIDENABLE' })
      // A label of an older build, which said nothing of skills, by an agent that is a service agent now: never.
      const older = answer('From the agent, long ago.', {}, { direct: { agents: [{ key: 'svc', kind: 'service' }], saVrids: ['v1'] } })
      const w1 = world([older], { agents: { svc: [DANA] }, service: ['svc'] })
      expect(await widenOK(older, String(older.labelVer), 'everyone', { deps: w1.deps })).to.include({ code: 'SHARE_NOT_ALLOWED_AGENT' })
      // Its work no label says is its, as before labels: never.
      const guest = answer('A guest agent answered.', { respondingAgentKey: 'svc' }, {})
      const w2 = world([guest], { service: ['svc'] })
      expect(await widenOK(guest, String(guest.labelVer), 'everyone', { deps: w2.deps })).to.include({ code: 'SHARE_NOT_ALLOWED_AGENT' })
    })

    it('a share with people names those who cannot open the sources', async () => {
      const a = answer('R says.', {}, { direct: { records: [R] } })
      const w = world([a])
      const result = await widenOK(a, String(a.labelVer), { userIds: [BOB, CAROL] }, { deps: w.deps, session })
      expect(result).to.deep.equal({ ok: true, cannotOpen: [BOB] })
    })
  })

  describe('what a hidden row keeps', () => {
    it('only its place: no text, length, sources, steps, model or feedback', () => {
      const a = answer('R says revenue grew 12%.', {
        seq: 4,
        changeRev: 9,
        modelInfo: { modelKey: 'm' },
        feedback: [{ isHelpful: true }],
        citations: [{ citationId: 'c1' }],
        followUpQuestions: [{ question: 'More on R?' }],
        respondingAgentKey: 'agent-1',
        runId: 'run-1',
      }, { direct: { records: [R] } })
      const view = hiddenView(a)
      expect(view).to.have.all.keys(
        '_id', 'sessionId', 'messageType', 'content', 'contentFormat', 'citations', 'attachments', 'referenceData',
        'followUpQuestions', 'reasoning', 'tools', 'parts', 'seq', 'changeRev', 'createdAt', 'requestedBy',
      )
      expect(view.content).to.equal('')
    })

    it('who asked, also when the row names them only as its sender', () => {
      const a = answer('R says.', { requestedBy: undefined, senderId: CAROL }, { direct: { records: [R] } })
      const view = hiddenView(a)
      expect(view).to.not.have.property('requestedBy')
      expect(view).to.include({ senderId: CAROL, content: '' })
    })

    it('keeps how sure the model was only on an answer shared with the reader, never on one hidden from them', () => {
      const sure = answer('R says revenue grew 12%.', { confidence: 'Very High' }, { direct: { records: [R] } })
      expect(hiddenView(sure)).to.not.have.property('confidence')
      const shared = consentedView(sure, { sharedText: (text) => text })
      expect(shared).to.include({ sharedWithYou: true, confidence: 'Very High' })
      // Only the level's word: anything else stored there is not passed on.
      const odd = answer('R says revenue grew 12%.', { confidence: { level: 'High', why: 'R' } }, { direct: { records: [R] } })
      expect(consentedView(odd, { sharedText: (text) => text })).to.not.have.property('confidence')
    })

    // Night test G4 (2026-12-12): a harness answer that ran code read nothing private, yet the others were told it used
    // content they don't have access to. What is true of a label that can't be relied on is whose access made it.
    it("an answer whose label is incomplete reads as made with its asker's access, never as content the reader lacks", () => {
      const ran = answer('F(15) is 610.', {}, { complete: false, incomplete: ['harness_label_incomplete'] })
      const shown = hiddenRowFor(ran, { verdict: 'hidden', reason: 'label_incomplete' }, { userId: CAROL })
      expect(shown.content).to.equal("You can't see this answer. It was made with the access of the person who asked. Ask the question yourself to get an answer from what you can open.")
      expect(shown.answerHidden).to.include({ reason: 'personal' })
      // A stop before its label was whole still says it was stopped.
      const stopped = { ...ran, status: 'stopped' }
      expect((hiddenRowFor(stopped, { verdict: 'hidden', reason: 'label_incomplete' }, { userId: CAROL }).answerHidden as { reason: string }).reason).to.equal('stopped')
    })

    it('an answer whose sources are not known says that with or without a reader named: nobody lost a source', () => {
      const row = answer('F(15) is 610.')
      const unnamed = { redacted: true, reason: 'sources_not_known' }
      for (const of of [undefined, { userId: CAROL }]) {
        const shown = hiddenRowFor(row, { verdict: 'hidden', reason: 'unnamed' }, of)
        expect(shown.answerHidden).to.deep.equal(unnamed)
        expect(shown.content).to.match(/^Not everyone in this chat can see this answer, because its sources aren't known\. Ask the question yourself/)
      }
      expect(hiddenRowFor(row, { verdict: 'hidden', reason: 'sources' }).answerHidden).to.include({ reason: 'no_longer_accessible' })
    })

    it("a person's own failed run hides from them as an answer does", () => {
      const failed = { ...answer('Error quoting R.'), messageType: 'error', errorCode: 'X' }
      const shown = hiddenRowFor(failed, { verdict: 'hidden', reason: 'sources' })
      expect(shown.messageType).to.equal('bot_response')
      expect(shown.content).to.not.include('R')
      expect(shown).to.not.have.property('errorCode')
    })

    it('an answer removed with a deleted source says so before any lack of access, and gives nothing else', async () => {
      const removed = answer('', {
        sourceRemoved: true,
        citations: [{ citationId: 'c1' }],
        parts: [{ type: 'tool_call', resultSummary: 'R-step' }],
      }, { direct: { records: [R] } })
      const told = { content: "You can't see this answer. A source it used was deleted.", sourceRemoved: true, answerHidden: { redacted: true, reason: 'deleted' } }
      // The removal takes the label's sources away, so the label alone reads as no access.
      const row = { ...removed, provenance: null }
      const perRecordView = async <M extends object>(rows: M[]): Promise<M[]> => rows
      const bob = await readerView(reader(BOB), session, [row], { deps: world([row]).deps, member: true, perRecordView })
      expect(bob.rows[0]).to.deep.equal({ ...hiddenView(row), ...told })
      expect(hiddenRowFor(row, { verdict: 'unchecked' }, { userId: BOB })).to.deep.equal({ ...hiddenView(row), ...told })
      // Only the mark itself counts, never an older object value.
      const old = { ...row, sourceRemoved: { scope: 'whole' } }
      const shown = hiddenRowFor(old, { verdict: 'hidden', reason: 'label_missing' }, { userId: BOB })
      expect(shown.answerHidden).to.deep.equal({ redacted: true, reason: 'no_access' })
      expect(shown).to.not.have.property('sourceRemoved')
    })
  })

  describe("someone else's failed run in a chat", () => {
    const CANARY = 'HELIOTROPE-F-2208'
    const WORDS = `${CANARY} the model refused 'R plan.xlsx'`
    const LINE = "This question couldn't be answered. Only the person who asked can see why."
    /** What a failed run's row may hold beside its words. */
    const HELD = {
      errorCode: `code-${CANARY}`,
      respondingAgentKey: `agent-${CANARY}`,
      referenceData: [{ name: `source-${CANARY}` }],
      citations: [{ citationId: `cit-${CANARY}` }],
      tools: [{ toolName: `tool-${CANARY}` }],
      reasoning: [{ content: `why-${CANARY}` }],
      metadata: { reason: CANARY },
      unavailableTools: [{ displayName: `tool-${CANARY}` }],
      seq: 7,
      changeRev: 9,
    }
    const failed = (over: Record<string, unknown> = {}, labelOver: Record<string, unknown> | null = null) =>
      answer(WORDS, { messageType: 'error', ...HELD, ...over }, labelOver)
    const keepAll = async <M extends object>(rows: M[]): Promise<M[]> => rows
    const read = async (who: string, row: ReaderRow & Record<string, unknown>, w: World, chat: ReaderSession = session, extra: Record<string, unknown> = {}) => {
      const q = { ...question('What does R say?'), _id: nextId() }
      const out = await readerView({ ...reader(who), identity: { userId: who } }, chat, [q, row], { deps: w.deps, member: true, perRecordView: keepAll, ...extra })
      return { row: out.rows[1] as Record<string, unknown>, verdict: out.verdicts.get(String(row._id)) }
    }
    const CASES: Array<[string, () => ReaderRow & Record<string, unknown>, { fail?: boolean }?]> = [
      // As the stop of a removed asker's run, and the recovery of a run whose server died, store theirs.
      ['with no label', () => failed()],
      ['that read what the reader cannot open', () => failed({}, { direct: { records: [R] } })],
      ["that used its asker's own tools", () => failed({}, { direct: { personal: [DANA] } })],
      ['whose label is incomplete', () => failed({}, { complete: false, incomplete: ['x'] })],
      ['whose label is of another text', () => ({ ...failed({}, { pub: true }), content: `${WORDS} later` })],
      ['whose check cannot run', () => failed({}, { direct: { records: [R] } }), { fail: true }],
    ]

    for (const [name, make, opts] of CASES) {
      it(`says that it failed, and nothing else of it: ${name}`, async () => {
        const row = make()
        const w = world([row], opts)
        const bob = await read(BOB, row, w)
        expect(bob.row).to.deep.equal({
          ...hiddenView(row),
          messageType: 'error',
          content: LINE,
          reasonWithheld: true,
        })
        expect(JSON.stringify(bob.row)).to.not.include(CANARY)
        // It is not shown to them, whatever it says: what else asks (a file it made) goes by the verdict.
        expect(bob.verdict?.verdict).to.be.oneOf(['hidden', 'unchecked'])
      })
    }

    it('reads alike whatever it read, so it tells nothing of that: the rows differ only in which row they are', async () => {
      const told = await Promise.all(
        CASES.map(async ([, make, opts]) => {
          const row = make()
          const { row: seen } = await read(BOB, row, world([row], opts))
          return Object.fromEntries(Object.entries(seen).filter(([k]) => k !== '_id'))
        }),
      )
      for (const row of told) expect(row).to.deep.equal(told[0])
    })

    it('its asker reads why, and no reader of another row learns it from theirs', async () => {
      const row = failed()
      const w = world([row])
      expect((await read(DANA, row, w)).row).to.include({ messageType: 'error', content: WORDS, errorCode: HELD.errorCode }).and.not.have.property('reasonWithheld')
    })

    it("the asker's own, once she can't open what it read, is still hers: no label hides it from her", async () => {
      const row = failed({ requestedBy: BOB }, { direct: { records: [R] } })
      const own = await read(BOB, row, world([row]))
      expect(own.row).to.include({ messageType: 'error', content: WORDS, errorCode: HELD.errorCode }).and.not.have.property('answerHidden')
      expect(own.verdict).to.include({ verdict: 'visible', basis: 'asker' })
    })

    it('one from before labels, hidden by its turn, says so too, and counts as not shown', async () => {
      const row = failed({ labelVer: undefined, createdAt: T0 })
      const w = world([row])
      w.deps.switchAt = async () => T2.getTime()
      const hides = async <M extends object>(rows: M[]): Promise<M[]> => rows.map((m) => ({ ...m, answerHidden: { redacted: true, reason: 'no_longer_accessible' } }))
      expect((await read(BOB, row, w)).verdict?.verdict, 'the control: read from before the rules').to.equal('visible')
      const bob = await read(BOB, row, w, session, { perRecordView: hides })
      expect(bob.row).to.include({ messageType: 'error', content: LINE, reasonWithheld: true })
      expect(JSON.stringify(bob.row)).to.not.include(CANARY)
      expect(bob.verdict?.verdict).to.equal('hidden')
    })

    it('one whose every source the reader can open reads no more than that (6.9); what else asks goes by its verdict', async () => {
      const row = failed({}, { direct: { records: [R] } })
      const carol = await read(CAROL, row, world([row]))
      expect(carol.row).to.deep.equal({ ...hiddenView(row), messageType: 'error', content: LINE, reasonWithheld: true })
      expect(carol.verdict?.verdict).to.equal('visible')
    })

    it('a row with no asker on record is the owner\'s: the others read that it failed', async () => {
      const row = failed({ requestedBy: undefined })
      const w = world([row])
      expect((await read(CAROL, row, w)).row).to.include({ messageType: 'error', content: LINE, reasonWithheld: true })
      expect((await read(DANA, row, w)).row).to.include({ content: WORDS })
    })

    it('a card or an answer of the same run hides as before', async () => {
      const card = { _id: nextId(), sessionId: ROOM, messageType: 'tool_call', requestedBy: DANA, content: CANARY, runId: 'run-1' }
      const a = answer(WORDS, {}, null)
      const w = world([card, a])
      expect((await read(BOB, a, w)).row).to.include({ messageType: 'bot_response' }).and.have.property('answerHidden')
      expect((await read(BOB, card, w)).row).to.include({ messageType: 'tool_call' }).and.have.property('answerHidden')
    })

    describe('that names only its sender, or nobody', () => {
      const perRecordView = async <M extends object>(rows: M[]): Promise<M[]> => rows
      const CANARY = 'CANARY-7Q2'
      const failedRun = { messageType: 'error', content: CANARY }
      const card = {
        messageType: 'tool_call',
        content: '',
        tools: [{ toolName: 'ask_user_question', toolResult: { questions: [{ question: CANARY }] } }],
      }
      for (const [kind, shape] of [['failed run', failedRun], ['question card', card]] as const) {
        for (const [who, by, theirs] of [
          ['its sender alone is shown to them and to no one else', { senderId: CAROL }, CAROL],
          ["that it is nobody's is shown to no one", { requestedBy: NOBODY }, undefined],
          ["no one is its owner's", {}, DANA],
        ] as const) {
          it(`a ${kind} that names ${who}`, async () => {
            const row = { _id: nextId(), ...shape, labelVer: nextId(), sessionId: ROOM, orgId: ORG, createdAt: T1, ...by }
            for (const labelRule of [true, false]) {
              // Without the label rule the per-record view alone decides on a card.
              if (!labelRule && kind === 'question card') continue
              const w = world([row])
              w.deps.labelRule = async () => labelRule
              // Nothing was said in the chat before this row.
              w.deps.rowsUpTo = async () => []
              for (const person of [DANA, CAROL, BOB]) {
                const view = await readerView(reader(person), session, [row], { deps: w.deps, member: true, perRecordView })
                expect(JSON.stringify(view.rows).includes(CANARY), `read by ${person}, label rule ${String(labelRule)}`).to.equal(person === theirs)
              }
            }
          })
        }
      }
    })

    it("in an agent's thread it hides as any answer, as before", async () => {
      const row = failed()
      const thread: ReaderSession = { ...session, _id: 'cccccccccccccccccccccccc', agentRoomId: ROOM, agentKey: 'sales' }
      const bob = (await read(BOB, { ...row, sessionId: thread._id }, world([{ ...row, sessionId: thread._id }]), thread)).row
      expect(bob).to.include({ messageType: 'bot_response', content: "You can't see this answer. It used content you don't have access to." })
      expect(bob).to.have.property('answerHidden')
      expect(bob).to.not.have.property('reasonWithheld')
      expect(JSON.stringify(bob)).to.not.include(CANARY)
    })
  })

  describe("what a reader is told of someone else's hidden answer: one class, never which source, tool or answer", () => {
    const U3 = "You can't see this answer. It used content you don't have access to."
    const perRecordView = async <M extends object>(rows: M[]): Promise<M[]> => rows
    const told = async (who: string, row: ReaderRow, w: World, at: ReaderSession = session) => {
      const view = (await readerView(reader(who), at, [row], { deps: w.deps, member: true, perRecordView })).rows[0] as Record<string, unknown>
      return { content: view.content, reason: (view.answerHidden as { reason?: unknown } | undefined)?.reason }
    }

    it("made with its asker's own access: a tool, server or skill on her sign-in", async () => {
      const a = answer('From your tracker.', {}, { direct: { records: [R], personal: [DANA] } })
      expect(await told(CAROL, a, world([a]))).to.deep.equal({
        content: "You can't see this answer. It was made with the access of the person who asked. Ask the question yourself to get an answer from what you can open.",
        reason: 'personal',
      })
    })

    it('an agent the reader cannot use', async () => {
      const a = answer('As the agent has it.', {}, { direct: { agents: [{ key: 'agent-1', kind: 'config' }] } })
      const w = world([a], { agents: { 'agent-1': [DANA, CAROL] } })
      expect(await told(BOB, a, w)).to.deep.equal({ content: "You can't see this answer. It used an agent you can't use.", reason: 'agent' })
      expect((await verdictsFor(CAROL, [a], w)).get(String(a._id))?.verdict).to.equal('visible')
    })

    it('a source that was deleted', async () => {
      const a = answer('R said.', {}, { direct: { records: [R] } })
      expect(await told(CAROL, a, world([a], { deleted: [R] }))).to.deep.equal({
        content: "You can't see this answer. A source it used was deleted.",
        reason: 'deleted',
      })
    })

    it('restricted records keep the note they always had', async () => {
      const a = answer('R says.', {}, { direct: { records: [R] } })
      expect(await told(BOB, a, world([a]))).to.deep.equal({ content: U3, reason: 'no_access' })
    })

    it('stopped before its label came', async () => {
      const a = answer('Two paragraphs so far.', { status: 'stopped' }, null)
      expect(await told(BOB, a, world([a]))).to.deep.equal({ content: 'The person who asked stopped this answer.', reason: 'stopped' })
    })

    it("an earlier answer, or a missing label, is never told apart from restricted records", async () => {
      const own = answer('From your tracker.', {}, { direct: { personal: [DANA] } })
      const followUp = answer('144.', {}, { parents: [{ id: own._id, ver: own.labelVer, mode: 'full' }] })
      const unlabelled = answer('No label.', {}, null)
      const w = world([own, followUp, unlabelled])
      for (const row of [followUp, unlabelled]) {
        expect(await told(CAROL, row, w), String(row.content)).to.deep.equal({ content: U3, reason: 'no_access' })
      }
    })

    it("an incomplete label reads as made with its asker's access: it may have read nothing the reader lacks", async () => {
      const partial = answer('Partly labelled.', {}, { complete: false, incomplete: ['untagged_prompt_part:tool'] })
      expect((await told(CAROL, partial, world([partial]))).reason).to.equal('personal')
    })

    it('says one class only, the first that applies', async () => {
      const a = answer('Tracker and R.', {}, {
        direct: { records: [R], personal: [DANA], agents: [{ key: 'agent-1', kind: 'config' }] },
      })
      expect((await told(BOB, a, world([a], { agents: { 'agent-1': [DANA] } }))).reason).to.equal('personal')
    })

    it("a failed run in an agent's thread reads as an answer hidden for the same class", async () => {
      const thread: ReaderSession = { ...session, _id: 'cccccccccccccccccccccccc', agentRoomId: ROOM, agentKey: 'sales' }
      const failed = answer('The tracker said no.', { messageType: 'error', sessionId: thread._id }, { direct: { personal: [DANA] } })
      const answered = answer('From your tracker.', { sessionId: thread._id }, { direct: { personal: [DANA] } })
      const w = world([failed, answered])
      expect(await told(CAROL, failed, w, thread)).to.deep.equal(await told(CAROL, answered, w, thread))
    })
  })

  describe('an answer its asker stopped before its label came', () => {
    const perRecordView = async <M extends object>(rows: M[]): Promise<M[]> => rows
    const viewOf = async (who: string, row: ReaderRow, w: World): Promise<Record<string, unknown>> =>
      (await readerView(reader(who), session, [row], { deps: w.deps, member: true, perRecordView })).rows[0] as Record<string, unknown>
    // What is saved when the stop comes first: the text so far, and no label.
    const stoppedEarly = (): ReaderRow & Record<string, unknown> => answer('Two paragraphs so far.', { status: 'stopped' }, null)

    it('anyone else is told only that it was stopped, with nothing of its text; its asker reads it', async () => {
      const a = stoppedEarly()
      const w = world([a])
      for (const who of [BOB, CAROL]) {
        const view = await viewOf(who, a, w)
        expect(view, who).to.deep.include({
          content: 'The person who asked stopped this answer.',
          answerHidden: { redacted: true, reason: 'stopped' },
        })
        expect(JSON.stringify(view)).to.not.include('Two paragraphs')
        expect(view).to.not.have.property('status')
      }
      expect(JSON.stringify(await viewOf(DANA, a, w))).to.include('Two paragraphs so far.')
    })

    it('one stopped before its label was whole (its last event never came) is told the same: it was stopped', async () => {
      const a = answer('Two paragraphs so far.', { status: 'stopped' }, { complete: false, incomplete: ['no_final_event'] })
      const w = world([a])
      for (const who of [BOB, CAROL]) {
        const view = await viewOf(who, a, w)
        expect(view, who).to.deep.include({
          content: 'The person who asked stopped this answer.',
          answerHidden: { redacted: true, reason: 'stopped' },
        })
        expect(JSON.stringify(view)).to.not.include('Two paragraphs')
      }
      expect(JSON.stringify(await viewOf(DANA, a, w))).to.include('Two paragraphs so far.')
      // Not stopped, the same label says whose access made it.
      const b = answer('Partly labelled.', {}, { complete: false, incomplete: ['no_final_event'] })
      expect(await viewOf(BOB, b, world([b]))).to.deep.include({ answerHidden: { redacted: true, reason: 'personal' } })
    })

    it('one stopped after its label came is judged by that label, as any answer', async () => {
      const a = answer('R says.', { status: 'stopped' }, { direct: { records: [R] } })
      const w = world([a])
      expect(await viewOf(BOB, a, w)).to.deep.include({ answerHidden: { redacted: true, reason: 'no_access' } })
      expect(JSON.stringify(await viewOf(CAROL, a, w))).to.include('R says.')
    })

    it('an answer with no label that was not stopped keeps the note of any hidden answer', async () => {
      const a = answer('No label.', {}, null)
      const w = world([a])
      expect(await viewOf(BOB, a, w)).to.deep.include({
        content: "You can't see this answer. It used content you don't have access to.",
        answerHidden: { redacted: true, reason: 'no_access' },
      })
    })

    it('a stopped answer from before labels reads as any answer from then', async () => {
      const a = answer('Old and stopped.', { status: 'stopped' }, null)
      delete a.labelVer
      const w = world([a])
      // Priya joined after the switch, so she never had the earlier view of it.
      expect(await viewOf(PRIYA, a, w)).to.deep.include({ answerHidden: { redacted: true, reason: 'no_access' } })
    })
  })

  describe('readerView: rows as the reader is given them', () => {
    it("Bob gets Dana's hidden answer as the fixed view, Carol gets it without Dana's steps", async () => {
      const q = question('What does R say?')
      const a = answer('R says.', { reasoning: [{ content: 'thinking about R' }], parts: [{ type: 'tool_call', toolName: 'knowledgegraph__fetch_record', resultSummary: 'R-step' }, { type: 'text', content: 'R says.' }] }, { direct: { records: [R] } })
      // The label was sealed over the stored parts.
      a.provenance = label({ direct: { records: [R] } }, String(a.labelVer), labelContentHash(String(a.content), a.parts))
      const w = world([q, a])
      const perRecordView = async <M extends object>(rows: M[]): Promise<M[]> => rows
      const bob = await readerView(reader(BOB), session, [q, a], { deps: w.deps, member: true, perRecordView })
      expect(bob.rows[1]).to.deep.include({ content: "You can't see this answer. It used content you don't have access to.", answerHidden: { redacted: true, reason: 'no_access' } })
      expect(JSON.stringify(bob.rows[1])).to.not.include('R-step')
      const carol = await readerView(reader(CAROL), session, [q, a], { deps: w.deps, member: true, perRecordView })
      expect(JSON.stringify(carol.rows[1])).to.include('R says.')
      expect(JSON.stringify(carol.rows[1])).to.not.include('R-step')
      expect(JSON.stringify(carol.rows[1])).to.not.include('thinking about R')
      const dana = await readerView(reader(DANA), session, [q, a], { deps: w.deps, member: true, perRecordView })
      expect(JSON.stringify(dana.rows[1])).to.include('R-step')
    })

    it("an answer with a step that names no tool stays with its asker, whatever its label allows", async () => {
      const q = question('What does R say?')
      const a = answer('R says.', { parts: [{ type: 'tool_call', resultSummary: 'R-step' }, { type: 'text', content: 'R says.' }] }, { direct: { records: [R] } })
      a.provenance = label({ direct: { records: [R] } }, String(a.labelVer), labelContentHash(String(a.content), a.parts))
      const w = world([q, a])
      const perRecordView = async <M extends object>(rows: M[]): Promise<M[]> => rows
      for (const who of [BOB, CAROL]) {
        const { rows } = await readerView(reader(who), session, [q, a], { deps: w.deps, member: true, perRecordView })
        expect(rows[1], who).to.deep.include({ content: "You can't see this answer. It was made with the access of the person who asked. Ask the question yourself to get an answer from what you can open.", answerHidden: { redacted: true, reason: 'personal' } })
        expect(JSON.stringify(rows[1]), who).to.not.include('R says.')
      }
      const dana = await readerView(reader(DANA), session, [q, a], { deps: w.deps, member: true, perRecordView })
      expect(JSON.stringify(dana.rows[1])).to.include('R says.')
    })

    describe('a source the asker narrowed the question to', () => {
      const perRecordView = async <M extends object>(rows: M[]): Promise<M[]> => rows
      const kept = { id: 'kb-kept', name: 'Handbook' }
      /** The question's sources as `who` reads them; the check asked about `picked` found `deleted` gone. */
      const appsFor = async (
        who: string,
        picked: string,
        over: { deleted?: string[]; unasked?: boolean; chat?: object; browsable?: string[]; recheckFails?: boolean; asks?: unknown[][] } = {},
      ) => {
        const q = { ...question('How many days?'), appliedFilters: { apps: [{ id: picked, name: 'Old handbook' }, kept] } }
        const w = world([q])
        w.deps.readable = async (reader, ids, _timeout, _known, _config, placeholders) => {
          over.asks?.push([reader.userId, [...ids], placeholders])
          if (over.recheckFails === true) throw new Error('down')
          const open = (over.browsable ?? []).filter(() => placeholders === true)
          return { readable: new Set(open), asked: new Set(ids), deleted: new Set(), failed: false, validUntil: Date.now() + 30_000 }
        }
        const known = {
          ...newReadable(),
          ids: new Set([kept.id]),
          asked: new Set(over.unasked === true ? [] : [`i:${picked}`, `i:${kept.id}`]),
          deleted: new Set(over.deleted ?? []),
        }
        const { rows } = await readerView(reader(who), { ...session, ...over.chat }, [q], { deps: w.deps, member: true, perRecordView, known })
        return (rows[0] as unknown as typeof q).appliedFilters.apps
      }
      // As the check answers them: an id of another organization is one that names nothing.
      const CLOSED: Array<[string, string, string[]]> = [
        ['an id nobody has', 'kb-invented', ['kb-invented']],
        ['an id of another organization', 'kb-elsewhere', ['kb-elsewhere']],
        ['one that is there and closed to them', 'kb-closed', []],
        ['their own, deleted since', 'kb-gone', ['kb-gone']],
      ]

      it('reads the same whether it is missing or not accessible, for its asker only', async () => {
        const told = await Promise.all(
          CLOSED.map(async ([, id, deleted]) => JSON.stringify(await appsFor(DANA, id, { deleted })).split(id).join('ID')),
        )
        expect(told[0]).to.equal(JSON.stringify([{ id: 'ID', name: 'Old handbook', deleted: true }, kept]))
        for (const [n, [what]] of CLOSED.entries()) expect(told[n], what).to.equal(told[0])
        for (const [what, id, deleted] of CLOSED)
          expect(await appsFor(CAROL, id, { deleted }), what).to.deep.equal([{ id, name: 'Old handbook' }, kept])
      })

      it('is not marked when it is a placeholder folder they may browse, nor when that could not be asked', async () => {
        const shown = [{ id: 'kb-folder', name: 'Old handbook' }, kept]
        const asks: unknown[][] = []
        expect(await appsFor(DANA, 'kb-folder', { browsable: ['kb-folder'], asks })).to.deep.equal(shown)
        expect(asks).to.deep.equal([[DANA, ['kb-folder'], true]])
        expect(await appsFor(DANA, 'kb-folder', { recheckFails: true })).to.deep.equal(shown)
      })

      it('is not marked in an agent\'s or a project\'s chat, nor when the check could not be made', async () => {
        for (const [what, id, deleted] of CLOSED)
          for (const over of [{ chat: { agentKey: 'agent-1' } }, { chat: { projectId: 'project-1' } }, { unasked: true }])
            expect(await appsFor(DANA, id, { deleted, ...over }), `${what} ${JSON.stringify(over)}`).to.deep.equal([
              { id, name: 'Old handbook' },
              kept,
            ])
      })
    })

    it("tells a reader of another person's answer that its steps were left out, and never its asker", async () => {
      const q = question('What does R say?')
      const a = answer('R says.', { reasoning: [{ content: 'thinking about R' }], parts: [{ type: 'tool_call', toolName: 'knowledgegraph__fetch_record', resultSummary: 'R-step' }, { type: 'text', content: 'R says.' }] }, { direct: { records: [R] } })
      a.provenance = label({ direct: { records: [R] } }, String(a.labelVer), labelContentHash(String(a.content), a.parts))
      const plain = answer('R says it plainly.', {}, { direct: { records: [R] } })
      const w = world([q, a, plain])
      const perRecordView = async <M extends object>(rows: M[]): Promise<M[]> => rows
      const carol = await readerView(reader(CAROL), session, [q, a, plain], { deps: w.deps, member: true, perRecordView })
      expect(carol.rows[1]).to.include({ activityWithheld: true })
      expect(carol.rows[2], 'nothing was left out').to.not.have.property('activityWithheld')
      expect(carol.rows[0]).to.not.have.property('activityWithheld')
      const dana = await readerView(reader(DANA), session, [q, a, plain], { deps: w.deps, member: true, perRecordView })
      for (const row of dana.rows) expect(row).to.not.have.property('activityWithheld')
      const bob = await readerView(reader(BOB), session, [q, a], { deps: w.deps, member: true, perRecordView })
      expect(bob.rows[1], 'a hidden answer says nothing of its steps').to.not.have.property('activityWithheld')
    })

    it("another person's quoted excerpt is left out; a reply's excerpt shows only to readers of the answer it quotes", async () => {
      const a = answer('R says revenue grew.', {}, { direct: { records: [R] } })
      const inline = question('Quoted excerpt:\n"""\nR says revenue grew.\n"""\n\nWhy?', CAROL)
      const reply = { ...question('And this?', CAROL), replyTo: { messageId: a._id, kind: 'answer', excerpt: 'R says revenue grew.', authorUserId: DANA } }
      const w = world([a, inline, reply])
      const perRecordView = async <M extends object>(rows: M[]): Promise<M[]> => rows
      const bob = await readerView(reader(BOB), session, [inline, reply], { deps: w.deps, member: true, perRecordView })
      expect(JSON.stringify(bob.rows)).to.not.include('revenue grew')
      expect((bob.rows[0] as { content: string }).content).to.equal('Why?')
      const carol = await readerView(reader(CAROL), session, [inline, reply], { deps: w.deps, member: true, perRecordView })
      expect((carol.rows[1] as { replyTo: { excerpt: string } }).replyTo.excerpt).to.equal('R says revenue grew.')
    })

    it("a reply's excerpt of an answer shared with the reader is the share's text of it; a reader of the whole answer keeps it", async () => {
      const a = answer('R says revenue grew.', {}, { direct: { records: [R] } })
      a.consent = { by: DANA, at: T1, ver: a.labelVer, scope: 'everyone' }
      // A stored excerpt is the answer's own text, so it can hold what the share takes out.
      const excerpt = 'R says revenue grew [chart](https://img.example.test/p.png?d=CANARY-REPLY).'
      const reply = { ...question('And this?', CAROL), replyTo: { messageId: a._id, kind: 'answer', excerpt, authorUserId: DANA } }
      const w = world([a, reply])
      // The reply check reads the share's text from the wiring, as `consentedView` does.
      configureVisibility({ sharedText: w.deps.sharedText })
      const perRecordView = async <M extends object>(rows: M[]): Promise<M[]> => rows
      const bob = await readerView(reader(BOB), session, [reply], { deps: w.deps, member: true, perRecordView })
      expect((bob.rows[0] as { replyTo: Record<string, unknown> }).replyTo).to.include({ excerpt: 'R says revenue grew .' })
      expect(JSON.stringify(bob.rows)).to.not.include('CANARY-REPLY')
      const carol = await readerView(reader(CAROL), session, [reply], { deps: w.deps, member: true, perRecordView })
      expect((carol.rows[0] as { replyTo: { excerpt: string } }).replyTo.excerpt).to.equal(excerpt)
    })

    it("a reply's excerpt of a shared answer is withheld when the share's text cannot be made", async () => {
      const a = answer('R says revenue grew.', {}, { direct: { records: [R] } })
      a.consent = { by: DANA, at: T1, ver: a.labelVer, scope: 'everyone' }
      const reply = { ...question('And this?', CAROL), replyTo: { messageId: a._id, kind: 'answer', excerpt: 'R says revenue grew.', authorUserId: DANA } }
      const w = world([a, reply])
      configureVisibility({ sharedText: (): string => { throw new Error('share text unavailable') } })
      const perRecordView = async <M extends object>(rows: M[]): Promise<M[]> => rows
      const bob = await readerView(reader(BOB), session, [reply], { deps: w.deps, member: true, perRecordView })
      expect((bob.rows[0] as { replyTo: Record<string, unknown> }).replyTo).to.include({ excerpt: '', withheld: true })
    })

    it('with no endpoint to ask, an answer that names a record hides, though its label let it through', async () => {
      const a = answer('R says [1].', { citations: [{ citationId: { _id: 'c1', metadata: { recordId: R } } }] }, { direct: { records: [R] } })
      const w = world([a])
      const view = await readerView(reader(DANA), session, [a], { deps: w.deps, member: true })
      expect((view.rows[0] as { answerHidden?: unknown }).answerHidden).to.deep.equal({ redacted: true, reason: 'access_check_unavailable' })
      const plain = answer('Nothing named.', { seq: 2 }, { pub: true })
      setConversationRepository({ listLabelledAnswers: async () => [{ seq: 2, labelVer: plain.labelVer }], listRedactedRecordIds: async () => [] } as never)
      const w2 = world([plain])
      const shown = await readerView(reader(BOB), session, [plain], { deps: w2.deps, member: true })
      expect((shown.rows[0] as { content?: unknown }).content).to.equal('Nothing named.')
    })
  })

  describe('includableRows: what the sender\'s model is given', () => {
    it("Dana's own earlier answer goes to her model, sealed with its row and version", async () => {
      const q = question('What does R say?')
      const a = answer('R says.', {}, { direct: { records: [R] } })
      const w = world([q, a])
      const rows = await includableRows(reader(DANA), session, [q, a], { deps: w.deps })
      expect(rows[1]).to.include({ content: 'R says.', _ref: a._id, _ver: a.labelVer })
      expect(rows[0]).to.include({ _ref: q._id, _ver: 'legacy' })
    })

    it("Dana's answer goes empty to Bob's model, and to Carol's unless she replied to it", async () => {
      const q = question('What does R say?')
      const a = answer('R says.', { tools: [{ toolName: 't', toolResult: 'R raw' }] }, { direct: { records: [R] } })
      const w = world([q, a])
      const bob = await includableRows(reader(BOB), session, [q, a], { deps: w.deps })
      expect(bob[1]).to.include({ content: '' })
      expect(bob[1]).to.not.have.property('_ref')
      const carol = await includableRows(reader(CAROL), session, [q, a], { deps: w.deps })
      expect(carol[1]).to.include({ content: '' })
      const replied = await includableRows(reader(CAROL), session, [q, a], { deps: w.deps, replyTargetId: String(a._id) })
      expect(replied[1]).to.include({ content: 'R says.', _ref: a._id })
      expect((replied[1] as { tools: unknown[] }).tools).to.deep.equal([])
    })

    it("another person's answer that restricts nobody goes as text", async () => {
      const a = answer('Hello.', {}, { pub: true })
      const w = world([a])
      const rows = await includableRows(reader(BOB), session, [a], { deps: w.deps })
      expect(rows[0]).to.include({ content: 'Hello.', _ref: a._id })
    })

    it("an answer Dana lost access to: still shown to her, but none of it goes to her own model, whatever it cites", async () => {
      // Main's history filter (`historyForModel`) empties only what cites a record she lost; the label names every
      // source the run read, cited or not (a tool's result, a card's run), so the label decides her model too.
      const a = answer('R2 says.', {}, { direct: { records: [R2] } })
      const w = world([a])
      w.deps.readable = async (_who, ids) => ({ readable: new Set(), asked: new Set(ids), deleted: new Set(), failed: false, validUntil: Date.now() + 1000 })
      const rows = await includableRows(reader(DANA), session, [a], { deps: w.deps })
      expect(rows[0]).to.include({ content: '' }).and.not.have.property('_ref')
      const bobs = await includableRows(reader(BOB), session, [a], { deps: w.deps })
      expect(bobs[0]).to.include({ content: '' })
    })

    it("another person's quoted excerpt never reaches the sender's model", async () => {
      const inline = question('Quoted excerpt:\n"""\nR says revenue grew.\n"""\n\nWhy?', DANA)
      const w = world([inline])
      const rows = await includableRows(reader(BOB), session, [inline], { deps: w.deps })
      expect(rows[0]).to.include({ content: 'Why?' })
    })

    describe("an answer shared with the sender enters their history as the share's text, however they could see it", () => {
      const TEXT = 'R says revenue grew [chart](https://img.example.test/p.png?d=CANARY-URL).'
      // What the share shows: the world's `sharedText` takes the link out.
      const SHARED_TEXT = 'R says revenue grew .'
      type Row = ReaderRow & Record<string, unknown>
      const shared = (scope: 'everyone' | 'people', to: string[] = []): Row => {
        const a = answer(TEXT, { tools: [{ toolName: 't', toolResult: 'R raw' }] }, { direct: { records: [R] } })
        a.consent = { by: DANA, at: T1, ver: a.labelVer, scope }
        if (scope === 'people') a.consentTo = to.map((userId) => ({ userId, memberSince: memberSinceOf(session, userId) }))
        return a
      }
      const given = async (who: string, rows: Row[], w: World) => (await includableRows(reader(who), session, rows, { deps: w.deps })) as Row[]

      it("Carol, who can open R too, is given Dana's shared answer as the share's text, sealed", async () => {
        const a = shared('everyone')
        const [row] = await given(CAROL, [a], world([a]))
        expect(row).to.include({ content: SHARED_TEXT, _ref: String(a._id), _ver: a.labelVer })
        expect(row?.tools).to.deep.equal([])
      })

      it('Bob, who sees it only through the share, is given the same text: no image, no address', async () => {
        const a = shared('everyone')
        const [row] = await given(BOB, [a], world([a]))
        expect(row).to.include({ content: SHARED_TEXT, _ref: String(a._id), _ver: a.labelVer })
        expect(JSON.stringify(row)).to.not.include('CANARY-URL')
      })

      it('a share with Bob by name reaches his model; Carol, not named, gets it empty as before', async () => {
        const a = shared('people', [BOB])
        const w = world([a])
        expect((await given(BOB, [a], w))[0]).to.include({ content: SHARED_TEXT, _ref: String(a._id) })
        const [carols] = await given(CAROL, [a], w)
        expect(carols).to.include({ content: '' })
        expect(carols).to.not.have.property('_ref')
      })

      it("Bob's turn gets the share's text though the history filter before the check emptied his copy of the answer", async () => {
        // The per-record view empties an answer whose sources the sender can't open; the share is why he may have it.
        const a = shared('people', [BOB])
        const emptied: Row = { ...a, content: '', answerHidden: { redacted: true, reason: 'no_longer_accessible' } }
        const [row] = await given(BOB, [emptied], world([a]))
        expect(row).to.include({ content: SHARED_TEXT, _ref: String(a._id), _ver: a.labelVer })
        expect(row?.tools).to.deep.equal([])
      })

      it("the share's text keeps none of the marks an earlier check left on his copy", async () => {
        const a = shared('people', [BOB])
        const marked: Row = { ...a, content: '', answerHidden: { redacted: true, reason: 'no_longer_accessible' }, _withheld: true }
        const [row] = await given(BOB, [marked], world([a]))
        expect(row).to.include({ content: SHARED_TEXT, _ref: String(a._id) })
        expect(row).to.not.have.property('answerHidden')
        expect(row).to.not.have.property('_withheld')
      })

      it('a share covers the version it was made for: once the answer is written again, his turn gets nothing of it', async () => {
        const a = shared('people', [BOB])
        const newer: Row = { ...a, labelVer: nextId(), content: 'R says revenue grew 15%.' }
        newer.provenance = label({ direct: { records: [R] } }, newer.labelVer as string, labelContentHash(newer.content as string, newer.parts as never))
        const [row] = await given(BOB, [{ ...newer, content: '' }], world([newer]))
        expect(row).to.include({ content: '' })
        expect(row).to.not.have.property('_ref')
      })

      it('the stored row decides: passed without its share it still enters as the text; passed with one the store lacks, empty', async () => {
        const a = shared('everyone')
        const shown: Row = { ...a }
        delete shown.consent
        expect((await given(CAROL, [shown], world([a])))[0]).to.include({ content: SHARED_TEXT })
        const plain = answer(TEXT, {}, { direct: { records: [R] } })
        const forged = { ...plain, consent: { by: DANA, at: T1, ver: plain.labelVer, scope: 'everyone' } }
        expect((await given(CAROL, [forged], world([plain])))[0]).to.include({ content: '' })
      })
    })
  })

  describe('an answer built on one from before labels', () => {
    // Dana's room: Carol, Bob and Ivy joined before labels started (T0 < T1), Priya after (T2). Dana asked there
    // before labels; her old answer has no label. Carol then asks, and her new answer is given Dana's old one as text.
    const THREAD = 'dddddddddddddddddddddddd'
    let seqN = 0
    const legacy = (content: string, records: string[] = [], over: Record<string, unknown> = {}): ReaderRow & Record<string, unknown> => ({
      _id: nextId(),
      sessionId: ROOM,
      orgId: ORG,
      seq: ++seqN,
      messageType: 'bot_response',
      content,
      referenceData: records.map((id) => ({ id, recordId: id, name: id })),
      createdAt: T0,
      ...over,
    })
    const builtOn = (old: ReaderRow, asker = CAROL, mode = 'text', over: Record<string, unknown> = {}) =>
      answer('So the plan holds.', { seq: ++seqN, ...over }, { parents: [{ id: String(old._id), ver: 'legacy', mode }] }, asker)
    /** The per-record view: an answer naming a record the reader cannot open is withheld whole. */
    const mainView = (calls: string[] = []): Partial<VisibilityDeps> => ({
      perRecordView: async (reader, rows) => {
        calls.push(reader.userId)
        const opens = new Set(OPENS[reader.userId] ?? [])
        return rows.map((m) => {
          const named = ((m as { referenceData?: Array<{ recordId?: string }> }).referenceData ?? []).map((r) => r.recordId)
          return named.every((id) => id !== undefined && opens.has(id)) ? m : { ...m, answerHidden: { redacted: true, reason: 'no_longer_accessible' } }
        })
      },
    })
    const legacyWorld = (rows: ReaderRow[], over: Partial<VisibilityDeps> = {}): World => {
      const w = world(rows)
      Object.assign(w.deps, {
        rowsUpTo: async (_org: string, sessionId: string, seq: number, limit: number) =>
          rows
            .filter((r) => r.sessionId === sessionId && (r.seq as number) <= seq)
            .sort((a, b) => (b.seq as number) - (a.seq as number))
            .slice(0, limit),
        chats: async (_org: string, ids: readonly string[]) => new Map(ids.filter((id) => id === ROOM).map((id) => [id, session])),
        ...mainView(),
        ...over,
      })
      return w
    }
    const verdict = async (who: string, row: ReaderRow, w: World, on: ReaderSession = session) =>
      (await visibleRows(reader(who), on, [row], { deps: w.deps, member: true })).get(String(row._id))?.verdict

    it('a reader who could read the room before labels reads it while the per-record view still shows them the old answer', async () => {
      const old = legacy('Old: R says the launch moved.', [R])
      const fresh = builtOn(old)
      const w = legacyWorld([old, fresh])
      expect(await verdict(CAROL, fresh, w), 'Carol, its asker, can open R').to.equal('visible')
      expect(await verdict(DANA, fresh, w), 'Dana asked the old answer').to.equal('visible')
      expect(await verdict(BOB, fresh, w), 'Bob cannot open R').to.equal('hidden')
      expect(await verdict(PRIYA, fresh, w), 'Priya joined after labels started').to.equal('hidden')
    })

    it('partial access is not enough, and an old answer naming nothing passes for every earlier reader', async () => {
      const both = legacy('Old: R and R2.', [R, R2])
      const onBoth = builtOn(both, DANA)
      const plain = legacy('Old: nothing named.')
      const onPlain = builtOn(plain, DANA)
      const w = legacyWorld([both, onBoth, plain, onPlain])
      expect(await verdict(IVY, onBoth, w), 'Ivy can open R, not R2').to.equal('hidden')
      expect(await verdict(CAROL, onBoth, w)).to.equal('visible')
      expect(await verdict(BOB, onPlain, w)).to.equal('visible')
      expect(await verdict(PRIYA, onPlain, w)).to.equal('hidden')
    })

    it('a verdict stored before what its label names counted beside the lists is not served', async () => {
      const old = legacy('Old: nothing named.')
      const fresh = builtOn(old)
      const kept = new Map<string, unknown>()
      const shared = { get: async (key: string) => kept.get(key) ?? null, set: async (key: string, value: unknown) => void kept.set(key, value) }
      const read = async (over: Partial<VisibilityDeps> = {}) =>
        verdict(BOB, fresh, legacyWorld([old, fresh], {
          epochs: { values: async (keys) => keys.map(() => '1') },
          store: new VerdictStore({ shared: () => shared as never }),
          ...over,
        }))
      expect(await read()).to.equal('visible')
      expect([...kept.values()], 'it is stored').to.have.length(1)
      const closed = { perRecordView: (async (_r: unknown, rows: ReaderRow[]) => rows.map((m) => ({ ...m, answerHidden: { redacted: true, reason: 'no_longer_accessible' } }))) as never }
      expect(await read(closed), 'one of now is served').to.equal('visible')
      const before = [...kept].map(([key, value]) => [key.replace(/:\d+$/, ':17'), value] as const)
      kept.clear()
      for (const [key, value] of before) kept.set(key, value)
      expect(await read(closed)).to.equal('hidden')
    })

    it("the asker's next turn is given her own answer built on the old one", async () => {
      const old = legacy('Old: R says the launch moved.', [R])
      const q = question('So what now?', CAROL)
      const fresh = builtOn(old)
      const w = legacyWorld([old, q, fresh])
      const rows = await includableRows(reader(CAROL), session, [old, q, fresh], { deps: w.deps })
      expect(rows[2]).to.include({ content: 'So the plan holds.', _ref: fresh._id, _ver: fresh.labelVer })
    })

    it("a private thread's answer built on its room's old answer: read by the room's share rows", async () => {
      const old = legacy('Old: R says the launch moved.', [R])
      const thread: ReaderSession = { _id: THREAD, orgId: ORG, userId: CAROL, parentId: ROOM }
      const fresh = builtOn(old, CAROL, 'text', { sessionId: THREAD })
      const w = legacyWorld([old, fresh])
      expect(await verdict(CAROL, fresh, w, thread)).to.equal('visible')
      const strangers = legacyWorld([old, fresh], { chats: async () => new Map([[ROOM, { ...session, sharedWith: [] }]]) })
      // With no share row of hers in the room the old answer is not hers to read, but what she asked stays hers.
      expect(await verdict(CAROL, fresh, strangers, thread), 'no share row of hers in the room').to.equal('visible')
    })

    it('fails closed: a turn, a chat or a record check that cannot be read leaves the answer unchecked', async () => {
      const old = legacy('Old: R says the launch moved.', [R])
      // Ivy's answer, read by Carol: a check that cannot answer hides it from her.
      const fresh = builtOn(old, IVY)
      const thread: ReaderSession = { _id: THREAD, orgId: ORG, userId: CAROL, parentId: ROOM }
      const inThread = builtOn(old, CAROL, 'text', { sessionId: THREAD })
      const failing = (over: Partial<VisibilityDeps>) => legacyWorld([old, fresh, inThread], over)
      expect(await verdict(CAROL, fresh, failing({ rowsUpTo: async () => { throw new Error('store down') } }))).to.equal('unchecked')
      expect(await verdict(CAROL, fresh, failing({ rowsUpTo: async () => [] }))).to.equal('unchecked')
      expect(await verdict(CAROL, fresh, failing({
        perRecordView: async (_r, rows) => rows.map((m) => ({ ...m, answerHidden: { redacted: true, reason: 'access_check_unavailable' } })),
      }))).to.equal('unchecked')
      // Carol's own answer in her thread: a check that cannot answer leaves it hers, as the per-record view shows it.
      expect(await verdict(CAROL, inThread, failing({ chats: async () => { throw new Error('store down') } }), thread)).to.equal('visible')
      // The room is gone: still hers, as she asked it.
      expect(await verdict(CAROL, inThread, failing({ chats: async () => new Map() }), thread), 'the room is gone').to.equal('visible')
    })

    it('a turn the store has not read by the read’s deadline leaves the answer unchecked, at the deadline', async () => {
      const old = legacy('Old: R says the launch moved.', [R])
      const fresh = builtOn(old, IVY)
      const w = legacyWorld([old, fresh], { rowsUpTo: () => new Promise(() => undefined) })
      const verdicts = await settlesAt(50, () => visibleRows(reader(CAROL), session, [fresh], { deps: w.deps, member: true, timeoutMs: 50 }))
      expect(verdicts.get(String(fresh._id))?.verdict).to.equal('unchecked')
    })

    it('never through the old view: a row written under the rules, a full parent, or one labelled since', async () => {
      const late = legacy('Late: written by an older build after the room took on the rules.', [], { createdAt: T2 })
      // Ivy's, read by Carol: no label hides an answer from its own asker.
      const onLate = builtOn(late, IVY)
      const roomStamped: ReaderSession = { ...session, privacyStampedAt: T1 }
      const stamped = legacyWorld([late, onLate])
      expect(await verdict(CAROL, onLate, stamped, roomStamped)).to.equal('hidden')
      expect(await verdict(CAROL, onLate, stamped), 'control: the same row in a room never stamped').to.equal('visible')
      const old = legacy('Old: nothing named.')
      const full = builtOn(old, CAROL, 'full')
      expect(await verdict(BOB, full, legacyWorld([old, full])), 'tool data never reached Bob').to.equal('hidden')
      const relabelled = legacy('New text.', [], { labelVer: nextId(), labelHistory: [{ ver: 'legacy' }] })
      const onOld = builtOn(relabelled)
      expect(await verdict(BOB, onOld, legacyWorld([relabelled, onOld]))).to.equal('hidden')
    })

    it("an old solo chat shared since: its owner keeps her new answer; who joined before labels reads it too", async () => {
      const SOLO = 'cccccccccccccccccccccccc'
      const solo = (addedAt: Date): ReaderSession => ({ _id: SOLO, orgId: ORG, userId: DANA, sharedWith: [{ userId: BOB, accessLevel: 'write', addedAt }] })
      const old = legacy('Old: nothing named.', [], { sessionId: SOLO })
      const fresh = answer('Next.', { sessionId: SOLO, seq: ++seqN }, { parents: [{ id: String(old._id), ver: 'legacy', mode: 'text' }] }, DANA)
      const w = legacyWorld([old, fresh], { chats: async () => new Map() })
      expect(await verdict(DANA, fresh, w, solo(T2))).to.equal('visible')
      expect(await verdict(BOB, fresh, w, solo(T2)), 'shared with Bob after labels started').to.equal('hidden')
      expect(await verdict(BOB, fresh, w, solo(T0)), 'shared with Bob before').to.equal('visible')
      const withTools = answer('Next.', { sessionId: SOLO, seq: ++seqN }, { parents: [{ id: String(old._id), ver: 'legacy', mode: 'full' }] }, DANA)
      const wt = legacyWorld([old, withTools], { chats: async () => new Map() })
      expect(await verdict(DANA, withTools, wt, solo(T0))).to.equal('visible')
      expect(await verdict(BOB, withTools, wt, solo(T0)), 'her tool data never reached Bob').to.equal('hidden')
    })
  })

  describe('a row withheld from the sender reaches the AI backend unsealed, so no answer is built on it', () => {
    // Bob asked first, and his answer read a file only he can open. Dana asks next.
    const BOBS_FILE = 'rec-bobs-file'
    const bobsWorld = (rows: ReaderRow[]): World => {
      const w = world(rows)
      w.deps.readable = async (who, ids) => {
        const opens = new Set(who.userId === BOB ? [BOBS_FILE] : (OPENS[who.userId] ?? []))
        return { readable: new Set(ids.filter((id) => opens.has(id))), asked: new Set(ids), deleted: new Set(), failed: false, validUntil: Date.now() + 30_000 }
      }
      return w
    }
    const bobsTurn = () => {
      const q = question('What does my file say?', BOB)
      const a = answer("Bob's file says the launch moved.", {}, { direct: { records: [BOBS_FILE] } }, BOB)
      return [q, a] as const
    }
    const sealedAnswers = (sent: Array<Record<string, unknown>>) =>
      sent.filter((r) => r.role === 'bot_response' && typeof r._ref === 'string').map((r) => [r._ref, r._ver])

    it("Bob's answer goes to Dana's model empty and marked withheld, and the formatter does not seal it again", async () => {
      const [q, b] = bobsTurn()
      const w = bobsWorld([q, b])

      const rows = await includableRows(reader(DANA), session, [q, b], { deps: w.deps })
      const sent = formatPreviousConversations(rows as never, NO_RECORD_OPTIONS)

      expect(rows[1]).to.include({ content: '', _withheld: true })
      expect(rows[1]).to.not.have.any.keys('_ref', '_ver', '_pub')
      expect(sent[1]).to.include({ role: 'bot_response', content: '', _withheld: true })
      expect(sent[1]).to.not.have.any.keys('_ref', '_ver', '_pub')
    })

    it("Dana's next question is given her own earlier answer at its version and nothing of Bob's", async () => {
      const [qb, b] = bobsTurn()
      const qd = question('And what does R say?', DANA)
      const d = answer('R says revenue grew.', {}, { direct: { records: [R] } }, DANA)
      const w = bobsWorld([qb, b, qd, d])

      const sent = formatPreviousConversations((await includableRows(reader(DANA), session, [qb, b, qd, d], { deps: w.deps })) as never, NO_RECORD_OPTIONS)

      expect(sealedAnswers(sent)).to.deep.equal([[String(d._id), d.labelVer]])
      expect(JSON.stringify(sent)).to.not.include("Bob's file")
    })

    it('a shared copy the sender may no longer see (removed) reaches their model in no form; its sharer\'s, withheld', async () => {
      const copy = answer("Bob's file says the launch moved.", { messageType: 'shared_answer', authorUserId: BOB, removedAt: T2 }, { direct: { records: [BOBS_FILE] } }, BOB)
      const w = bobsWorld([copy])

      expect(formatPreviousConversations((await includableRows(reader(DANA), session, [copy], { deps: w.deps })) as never, NO_RECORD_OPTIONS)).to.deep.equal([])

      const [sent] = formatPreviousConversations((await includableRows(reader(BOB), session, [copy], { deps: w.deps })) as never, NO_RECORD_OPTIONS)
      expect(sent).to.include({ role: 'shared_answer', content: '', _withheld: true })
      expect(sent).to.not.have.any.keys('_ref', '_ver', '_pub')
    })

    it("a row the history filter emptied is not sealed either, whatever the label check said", async () => {
      const a = answer('', { answerHidden: { redacted: true, reason: 'no_longer_accessible' } }, { pub: true })
      expect(sealedRef(a, true)).to.not.have.any.keys('_ref', '_ver', '_pub')
      const [sent] = formatPreviousConversations([a] as never, NO_RECORD_OPTIONS)
      expect(sent).to.include({ content: '', _withheld: true })
      expect(sent).to.not.have.any.keys('_ref', '_ver', '_pub')
    })

    it("the chain: Dana reads both of her answers; Bob reads neither once the first used R; Carol reads both", async () => {
      const d1 = answer('R says revenue grew.', {}, { direct: { records: [R] } }, DANA)
      const d2 = answer('So the plan holds.', {}, { parents: [{ id: String(d1._id), ver: d1.labelVer, mode: 'text' }] }, DANA)
      const w = bobsWorld([d1, d2])
      for (const [who, expected] of [[DANA, 'visible'], [CAROL, 'visible'], [BOB, 'hidden']] as const) {
        const v = await verdictsFor(who, [d1, d2], w)
        expect([v.get(String(d1._id))?.verdict, v.get(String(d2._id))?.verdict], who).to.deep.equal([expected, expected])
      }
    })
  })

  describe('the public mark each sealed row carries (_pub)', () => {
    it('a complete answer that names nothing is public; one that names a record, and a question, are not', async () => {
      const q = question('Hi?')
      const open = answer('Hello.', {}, { pub: true })
      const named = answer('R says.', {}, { direct: { records: [R] } })
      const w = world([q, open, named])
      const rows = await includableRows(reader(DANA), session, [q, open, named], { deps: w.deps })
      expect(rows[0]).to.include({ _ref: q._id, _pub: false })
      expect(rows[1]).to.include({ _ref: open._id, _pub: true })
      expect(rows[2]).to.include({ _ref: named._id, _pub: false })
    })

    it('an answer built only on public versions is public; one built on a restricted version is not', async () => {
      const base = answer('Hello.', {}, { pub: true })
      const restricted = answer('R says.', {}, { direct: { records: [R] } })
      const onOpen = answer('Building on hello.', {}, { parents: [{ id: base._id, ver: base.labelVer, mode: 'text' }] })
      const onR = answer('Building on R.', {}, { parents: [{ id: restricted._id, ver: restricted.labelVer, mode: 'text' }] })
      const w = world([base, restricted, onOpen, onR])
      const rows = await includableRows(reader(DANA), session, [onOpen, onR], { deps: w.deps })
      expect(rows[0]).to.include({ _ref: onOpen._id, _pub: true })
      expect(rows[1]).to.include({ _ref: onR._id, _pub: false })
    })

    it('a mark, a share by grant, a consent, a label that says it is not public, or no label: never public', async () => {
      const base = answer('Hello.', {}, { pub: true })
      const marked = answer('Fetched.', {}, { pub: true, direct: { marks: [{ source: 'searx', ver: 1 }] } })
      const granted = answer('Via a share.', {}, { parents: [{ id: base._id, ver: base.labelVer, mode: 'grant' }] })
      const consented = answer('Shared.', { consent: { by: DANA, at: T1, ver: 'v', scope: 'everyone' } }, { pub: true })
      const saysNo = answer('Plain.', {}, { pub: false })
      const unlabelled = answer('No label.', {}, null)
      const w = world([base, marked, granted, consented, saysNo, unlabelled])
      const rows = await includableRows(reader(DANA), session, [marked, granted, consented, saysNo, unlabelled], { deps: w.deps })
      for (const row of rows) {
        expect(row).to.have.property('_ref')
        expect(row).to.include({ _pub: false })
      }
    })

    it('with the label rule off the mark is still read from the stored labels, and no access is asked', async () => {
      const open = answer('Hello.', {}, { pub: true })
      const named = answer('R says.', {}, { direct: { records: [R] } })
      const w = world([open, named])
      const rows = await includableRows(reader(DANA), session, [open, named], { deps: { ...w.deps, labelRule: async () => false } })
      expect(rows[0]).to.include({ _pub: true })
      expect(rows[1]).to.include({ _pub: false })
      expect(w.asked).to.deep.equal([])
    })

    it('a quote is marked by the version it quotes; a version not stored or a failed read is not public', async () => {
      const open = answer('Hello.', {}, { pub: true })
      const w = world([open])
      expect(await pubVersion(ORG, open, String(open.labelVer), { deps: w.deps })).to.equal(true)
      expect(await pubVersion(ORG, open, 'another-version', { deps: w.deps })).to.equal(false)
      const down: Partial<VisibilityDeps> = {
        ...w.deps,
        labels: async () => {
          throw new Error('store down')
        },
      }
      expect(await pubVersion(ORG, { _id: open._id, messageType: 'bot_response' }, String(open.labelVer), { deps: down })).to.equal(false)
    })
  })

  describe('an org whose answers are not judged by labels keeps the per-record view', () => {
    const off = (w: World): Partial<VisibilityDeps> => ({ ...w.deps, labelRule: async () => false })

    it('every row is shown, no access is asked and no label is read', async () => {
      const a = answer('Unlabelled.', { sourcesRead: null }, null)
      const w = world([a])
      w.deps.labels = async () => {
        throw new Error('no label is read')
      }
      const verdicts = await visibleRows(reader(BOB), session, [question('Q?'), a], { deps: off(w), member: true })
      expect(verdicts.get(String(a._id))).to.include({ verdict: 'visible', basis: 'before_labels' })
      expect(w.asked).to.deep.equal([])
    })

    it("every row goes through the per-record view, which decides what Bob sees", async () => {
      const q = question('What does R say?')
      const a = answer('R says.', {}, null)
      const w = world([q, a])
      const seen: unknown[][] = []
      const perRecordView = async <M extends object>(rows: M[]): Promise<M[]> => {
        seen.push(rows)
        return rows.map((m) => ((m as { messageType?: string }).messageType === 'bot_response' ? { ...m, answerHidden: { redacted: true, reason: 'no_access' } } : m))
      }
      const bob = await readerView(reader(BOB), session, [q, a], { deps: off(w), member: true, perRecordView, perRecordFor: () => false })
      expect(seen).to.have.length(1)
      expect(seen[0]).to.have.length(2)
      expect(bob.rows[1]).to.have.property('answerHidden')
      expect(bob.verdicts.get(String(a._id))).to.include({ verdict: 'hidden', reason: 'sources' })
      expect(bob.verdicts.get(String(q._id))).to.include({ verdict: 'visible' })
    })

    it("Dana's answers to cards reach Bob and Carol only as answered; Dana gets her own whole", async () => {
      type Row = ReaderRow & Record<string, unknown>
      const CARD = 'Which code word do you want: CANARY-PICK-1 or CANARY-PICK-2?'
      const PICKS = `User selections:\n1. "${CARD}" → CANARY-PICK-1`
      const asked = question('@assistant which code word?')
      const card: Row = {
        _id: nextId(),
        sessionId: ROOM,
        orgId: ORG,
        messageType: 'tool_call',
        requestedBy: DANA,
        inReplyTo: asked._id,
        content: '',
        tools: [{ toolName: 'ask_user_question', toolResult: { questions: [{ question: CARD }] } }],
      }
      // Bound to its card, as the app sends it; in the card's words with no binding; an approval's decision.
      const bound: Row = { ...question(PICKS), answersCard: card._id }
      const unbound: Row = question(`  ${PICKS}`)
      const decided: Row = question('Tool approval: allow')
      const rows = [asked, card, bound, unbound, decided]
      const w = world(rows)
      const perRecordView = async <M extends object>(list: M[]): Promise<M[]> => list
      const read = async (who: string) =>
        (await readerView(reader(who), session, rows, { deps: off(w), member: true, perRecordView })).rows as Row[]
      const byId = (got: Row[], id: unknown) => got.find((r) => String(r._id) === String(id)) as Row
      for (const who of [BOB, CAROL]) {
        const got = await read(who)
        expect(byId(got, bound._id).content, who).to.equal('User selections:\nAnswered a question from the assistant.')
        expect(byId(got, unbound._id).content, who).to.equal('User selections:\nAnswered a question from the assistant.')
        expect(byId(got, decided._id).content, who).to.equal('Tool approval:\nAnswered a question from the assistant.')
        expect(JSON.stringify([byId(got, bound._id), byId(got, unbound._id)]), who).to.not.include('CANARY-PICK')
        expect(byId(got, asked._id).content, who).to.equal('@assistant which code word?')
      }
      const dana = await read(DANA)
      expect(byId(dana, bound._id).content).to.equal(PICKS)
      expect(byId(dana, unbound._id).content).to.equal(`  ${PICKS}`)
      expect(byId(dana, decided._id).content).to.equal('Tool approval: allow')
      expect(w.asked).to.deep.equal([])
    })

    it("an answer to a card read with no id reaches others only as answered; its sender gets it whole", async () => {
      type Row = ReaderRow & Record<string, unknown>
      const PICKS = 'User selections:\n1. "Which code word?" → CANARY-PICK-1'
      const dana: Row = { ...question(PICKS) }
      delete dana._id
      // A collaborator's turn as the harness stores it: by `senderId` alone.
      const carol: Row = { ...question(PICKS), senderId: CAROL }
      delete carol._id
      delete carol.authorUserId
      const rows: Row[] = [dana, carol]
      const w = world([])
      const perRecordView = async <M extends object>(list: M[]): Promise<M[]> => list
      const read = async (who: string) =>
        (await readerView(reader(who), session, rows, { deps: off(w), member: true, perRecordView })).rows as Row[]
      const withheld = 'User selections:\nAnswered a question from the assistant.'
      expect((await read(BOB)).map((r) => r.content)).to.deep.equal([withheld, withheld])
      expect((await read(DANA)).map((r) => r.content)).to.deep.equal([PICKS, withheld])
      expect((await read(CAROL)).map((r) => r.content)).to.deep.equal([withheld, PICKS])
    })

    it("an answer to a card with an id, named only by its sender, reaches the owner only as answered; its sender gets it whole", async () => {
      type Row = ReaderRow & Record<string, unknown>
      const PICKS = 'User selections:\n1. "Which code word?" → CANARY-PICK-1'
      // A collaborator's turn as the harness stores it: by `senderId` alone.
      const carol: Row = { ...question(PICKS), senderId: CAROL }
      delete carol.authorUserId
      // Dana's own, named by her as the author: hers to read whole.
      const dana: Row = question(PICKS)
      const rows: Row[] = [carol, dana]
      const w = world(rows)
      const perRecordView = async <M extends object>(list: M[]): Promise<M[]> => list
      const read = async (who: string) =>
        (await readerView(reader(who), session, rows, { deps: off(w), member: true, perRecordView })).rows as Row[]
      const withheld = 'User selections:\nAnswered a question from the assistant.'
      expect((await read(DANA)).map((r) => r.content)).to.deep.equal([withheld, PICKS])
      expect((await read(CAROL)).map((r) => r.content)).to.deep.equal([PICKS, withheld])
      expect((await read(BOB)).map((r) => r.content)).to.deep.equal([withheld, withheld])
    })

    it("an answer that names its asker only by sender keeps its run ids for that sender alone", async () => {
      const a = answer('R says.', { requestedBy: undefined, senderId: CAROL, runId: 'run-carol' }, null)
      const w = world([a])
      const perRecordView = async <M extends object>(list: M[]): Promise<M[]> => list
      const read = async (who: string) =>
        (await readerView(reader(who), session, [a], { deps: off(w), member: true, perRecordView })).rows[0]
      expect(await read(CAROL)).to.include({ runId: 'run-carol' })
      expect(await read(DANA)).to.not.have.property('runId')
    })

    it("the sender's history goes as their own filter left it, sealed", async () => {
      const a = answer('R says.', {}, { direct: { records: [R] } })
      const w = world([a])
      const rows = await includableRows(reader(BOB), session, [a], { deps: off(w) })
      expect(rows[0]).to.include({ content: 'R says.', _ref: a._id, _ver: a.labelVer })
      expect(w.asked).to.deep.equal([])
    })

    it('a rule that cannot be read is taken as on', async () => {
      const a = answer('R says.', {}, { direct: { records: [R] } })
      const w = world([a])
      const verdicts = await visibleRows(reader(BOB), session, [a], {
        deps: {
          ...w.deps,
          labelRule: async () => {
            throw new Error('flags down')
          },
        },
        member: true,
      })
      expect(verdicts.get(String(a._id))).to.include({ verdict: 'hidden' })
    })
  })
})

describe('the reader that stands for every member (`everyMemberOf`): shown only what every member is shown', () => {
  afterEach(() => resetVisibility())

  /** The room before Priya joined: each way into it is older than the rules. */
  const earlier: ReaderSession = { ...session, sharedWith: (session.sharedWith as unknown[]).slice(0, 3) }
  let seq = 100
  /** An answer the previous release stored: no label, the records it showed in its references. */
  const old = (content: string, records: string[] = []): ReaderRow & Record<string, unknown> => ({
    _id: nextId(),
    sessionId: ROOM,
    orgId: ORG,
    seq: ++seq,
    messageType: 'bot_response',
    content,
    referenceData: records.map((id) => ({ id, recordId: id, name: id })),
    createdAt: T0,
  })
  const names = (m: object): string[] =>
    ((m as { referenceData?: Array<{ recordId?: string }> }).referenceData ?? []).map((r) => r.recordId as string)
  /** The per-record view for whoever reads: an answer that names a record they cannot open is withheld whole. */
  const recordView = (asked: Readable[]) => async <M extends object>(list: M[], settled: Readable): Promise<M[]> => {
    asked.push(settled)
    return list.map((m) =>
      names(m).length > 0 ? ({ ...m, answerHidden: { redacted: true, reason: 'no_longer_accessible' } } as M) : m,
    )
  }
  const shown = async (rows: ReaderRow[], w: World, on: ReaderSession, asked: Readable[] = []): Promise<boolean[]> => {
    const { rows: out, verdicts } = await readerView(everyMemberOf(ORG), on, rows, { deps: w.deps, perRecordView: recordView(asked) })
    return rows.map(
      (r, i) =>
        verdicts.get(String(r._id))?.verdict === 'visible' && (out[i] as { answerHidden?: unknown }).answerHidden === undefined,
    )
  }

  it('an answer that used nothing; not one that used a record, an agent or a tool of its asker’s', async () => {
    const plain = answer('Nothing used.')
    const onR = answer('From R.', {}, { direct: { records: [R] } })
    const byAgent = answer('By the agent.', {}, { direct: { agents: [{ key: 'agent-x', kind: 'config' }] } })
    const personal = answer('From her tool.', {}, { direct: { personal: [DANA] } })
    const rows = [plain, onR, byAgent, personal]
    // Everyone in the room may use the agent, and Carol can open R: still not every member is known to.
    const w = world(rows, { agents: { 'agent-x': [DANA, CAROL, BOB, IVY, PRIYA] } })
    expect(await shown(rows, w, session)).to.deep.equal([true, false, false, false])
    expect((await verdictsFor(CAROL, [onR], w)).get(String(onR._id))?.verdict, 'Carol herself (control)').to.equal('visible')
    expect(w.asked.map((a) => a.userId), 'the access service is asked only for Carol').to.deep.equal([CAROL])
  })

  it('an answer from before the rules: only while each way into the room is older, and as the per-record view shows it', async () => {
    const plainOld = old('Old: nothing named.')
    const namedOld = old('Old: R says the launch moved.', [R])
    const rows = [plainOld, namedOld]
    const w = world(rows)
    expect(await shown(rows, w, session), 'Priya joined after the rules').to.deep.equal([false, false])
    const asked: Readable[] = []
    expect(await shown(rows, w, earlier, asked), 'everyone was in before').to.deep.equal([true, false])
    expect(asked.length).to.be.greaterThan(0)
    expect(
      asked.every((known) => known.askNoOne === true && (known.deadline ?? 0) > Date.now()),
      'the per-record view asks no one, and its store reads keep the read’s deadline',
    ).to.equal(true)
  })

  it('an answer built on one from before the rules, given as text: the same', async () => {
    const before = old('Old: nothing named.')
    const built = answer('So the plan holds.', {}, { parents: [{ id: String(before._id), ver: 'legacy', mode: 'text' }] }, CAROL)
    const rows = [before, built]
    const w = world(rows)
    Object.assign(w.deps, {
      rowsUpTo: async () => [before],
      chats: async () => new Map(),
      perRecordView: async (_reader: Reader, list: ReaderRow[], _owner: unknown, opts: { known?: Readable }) => {
        expect(opts.known?.askNoOne, 'asks no one').to.equal(true)
        return list
      },
    })
    const verdict = async (on: ReaderSession) =>
      (await visibleRows(everyMemberOf(ORG), on, [built], { deps: w.deps })).get(String(built._id))?.verdict
    expect(await verdict(session), 'Priya joined after the rules').to.not.equal('visible')
    expect(await verdict(earlier)).to.equal('visible')
    // As the file gate reads it (`readerView`): the earlier turn, which takes the store a moment, is read within the
    // read's own deadline, not cut short because the reader asks no one.
    Object.assign(w.deps, {
      rowsUpTo: async () => {
        await new Promise((resolve) => setTimeout(resolve, 20))
        return [before]
      },
    })
    const { verdicts } = await readerView(everyMemberOf(ORG), earlier, rows, { deps: w.deps, perRecordView: recordView([]) })
    expect(verdicts.get(String(built._id))?.verdict, 'as the gate reads it').to.equal('visible')
  })

  it('stores no verdict, where a member’s is stored', async () => {
    const a = answer('Nothing used.')
    const w = world([a], { epochs: { values: async (keys) => keys.map(() => '1') } })
    const puts: unknown[] = []
    w.deps.store = { getMany: async () => new Map(), putMany: async (entries: unknown[]) => void puts.push(...entries) } as never
    await visibleRows(everyMemberOf(ORG), session, [a], { deps: w.deps })
    expect(puts, 'every member').to.deep.equal([])
    await verdictsFor(CAROL, [a], w)
    expect(puts.length, 'Carol (control)').to.be.greaterThan(0)
  })
})

describe('where others read the chat, the asker’s own answers from before the rules reach her model only while every member could read them then', () => {
  afterEach(() => resetVisibility())

  /** The room before Priya joined: each way into it is older than the rules. */
  const earlier: ReaderSession = { ...session, sharedWith: (session.sharedWith as unknown[]).slice(0, 3) as never }
  const solo: ReaderSession = { _id: ROOM, orgId: ORG, userId: DANA, sharedWith: [] }
  /** Dana's turn from before the rules: her question and its answer, with no label, its steps stored. */
  const oldTurn = (content = 'Old: the launch moved.', answerOver: Record<string, unknown> = {}, questionOver: Record<string, unknown> = {}) => {
    const q = { ...question('When is the launch?'), createdAt: T0, ...questionOver }
    const a = answer(content, { createdAt: T0, parts: [{ type: 'tool_call', resultSummary: 'step' }, { type: 'text', content }], ...answerOver }, null)
    delete a.labelVer
    return [q, a] as const
  }
  const toDana = async (on: ReaderSession, rows: ReaderRow[], opts: Record<string, unknown> = {}) =>
    includableRows(reader(DANA), on, rows, { deps: world(rows).deps, ...opts })
  const field = (row: object | undefined, key: string): unknown => (row as Record<string, unknown> | undefined)?.[key]

  it('one every member could read then is given as text, sealed, so the new answer names it as a parent', async () => {
    const [q, a] = oldTurn()
    const [, old] = await toDana(earlier, [q, a])
    expect(old).to.include({ content: 'Old: the launch moved.', _ref: a._id, _ver: 'legacy' })
    expect(field(old, 'parts')).to.deep.equal([])
  })

  it('one that a member who joined after the rules could not read then is skipped: nothing of it goes, so it is no parent', async () => {
    const [q, a] = oldTurn()
    const [asked, old] = await toDana(session, [q, a])
    expect(old).to.include({ content: '' })
    expect(old).to.not.have.property('_ref')
    expect(old).to.not.have.property('_ver')
    expect(field(old, 'parts')).to.deep.equal([])
    expect(asked, 'her question still goes: every member reads it').to.include({ content: 'When is the launch?', _ref: q._id })
  })

  it('a member added later changes what the next run is given', async () => {
    const [q, a] = oldTurn()
    expect(field((await toDana(earlier, [q, a]))[1], 'content')).to.equal('Old: the launch moved.')
    expect(field((await toDana(session, [q, a]))[1], 'content')).to.equal('')
  })

  it('the asker alone again is given everything, its steps too', async () => {
    const [q, a] = oldTurn()
    const [, old] = await toDana(solo, [q, a])
    expect(old).to.include({ content: 'Old: the launch moved.', _ref: a._id })
    expect(field(old, 'parts')).to.have.length(2)
  })

  it('one whose turn names a source is skipped though everyone came before: no member is asked about it', async () => {
    const turns: Array<[string, readonly ReaderRow[]]> = [
      ['a record it showed', oldTurn('Old: R says.', { referenceData: [{ id: R, recordId: R, name: R }] })],
      ['a citation', oldTurn('Old: cited.', { citations: [{ citationData: { metadata: { recordId: R } } }] })],
      ['a collection its question picked', oldTurn('Old: from the board.', {}, { appliedFilters: { kb: [{ id: 'kb-1', name: 'Board' }] } })],
      ['a file its question attached', oldTurn('Old: from the file.', {}, { attachments: [{ recordId: 'up-1', recordName: 'f.txt' }] })],
    ]
    for (const [what, turn] of turns) {
      expect(field((await toDana(earlier, [...turn]))[1], 'content'), what).to.equal('')
      expect(field((await toDana(solo, [...turn]))[1], 'content'), `${what}, where only she reads`).to.not.equal('')
    }
  })

  it('one that comes with what it used already taken out is judged by what is stored of it, whoever asks', async () => {
    const turns: Array<[string, readonly ReaderRow[]]> = [
      ['a record it showed', oldTurn('Old: R says.', { referenceData: [{ id: R, recordId: R, name: R }] })],
      ['a citation', oldTurn('Old: cited.', { citations: [{ citationData: { metadata: { recordId: R } } }] })],
      ['a file its question attached', oldTurn('Old: from the file.', {}, { attachments: [{ recordId: 'up-1', recordName: 'f.txt' }] })],
    ]
    const cut = (row: ReaderRow): ReaderRow => ({ ...row, referenceData: [], citations: [], attachments: [] }) as ReaderRow
    for (const [what, turn] of turns) {
      const rows = turn.map(cut)
      for (const who of [DANA, CAROL]) {
        const [, old] = await includableRows(reader(who), earlier, rows, { deps: world(rows).deps, unfiltered: [...turn] } as never)
        expect(field(old, 'content'), `${what}, asked by ${who}`).to.equal('')
        expect(old, what).to.not.have.property('_ref')
      }
    }
    const [q, a] = oldTurn()
    const [, plain] = await toDana(earlier, [cut(q), cut(a)], { unfiltered: [q, a] })
    expect(plain, 'control: one that used nothing').to.include({ content: 'Old: the launch moved.', _ref: a._id })
  })

  it('one whose stored rows do not match it, row for row, is skipped: what it used cannot be told', async () => {
    const [q, a] = oldTurn('Old: R says.', { referenceData: [{ id: R, recordId: R, name: R }] })
    const rows = [q, { ...a, referenceData: [] } as ReaderRow]
    const other = question('Another one', DANA)
    const given: Array<[string, readonly ReaderRow[]]> = [
      ['one row less', [a]],
      ['one row more', [other, q, a]],
      ['none', []],
      ['the answer under another id', [q, { ...a, _id: other._id } as ReaderRow]],
      ['the question under another id', [{ ...q, _id: other._id } as ReaderRow, { ...a, referenceData: [] } as ReaderRow]],
      ['in another order', [a, q]],
    ]
    for (const [what, unfiltered] of given) {
      const old = (await includableRows(reader(DANA), earlier, rows, { deps: world(rows).deps, unfiltered } as never))[1]
      expect(field(old, 'content'), what).to.equal('')
      expect(old, what).to.not.have.property('_ref')
    }
  })

  it('the one her question replies to is given all the same, as she picked it', async () => {
    const [q, a] = oldTurn()
    const [, old] = await toDana(session, [q, a], { replyTargetId: String(a._id) })
    expect(old).to.include({ content: 'Old: the launch moved.', _ref: a._id, _ver: 'legacy' })
  })

  it('one whose question is not in the window is skipped: its turn cannot be judged', async () => {
    const [, a] = oldTurn()
    expect(field((await toDana(earlier, [a]))[0], 'content')).to.equal('')
  })

  it('a chat visible to its project: given while it was so before the rules, skipped once it became so after them', async () => {
    const project: ReaderSession = { ...session, sharedWith: [], projectId: '7a0000000000000000000007', projectVisibility: 'project' }
    const [q, a] = oldTurn()
    expect(field((await toDana(project, [q, a]))[1], 'content')).to.equal('Old: the launch moved.')
    expect(field((await toDana({ ...project, projectVisibleAt: T2 }, [q, a]))[1], 'content')).to.equal('')
  })

  it('rows read with no id are judged the same: given while every member came before, skipped once one joined after', async () => {
    const [q, a] = oldTurn()
    delete q._id
    delete a._id
    expect(field((await toDana(earlier, [q, a]))[1], 'content')).to.equal('Old: the launch moved.')
    expect(field((await toDana(session, [q, a]))[1], 'content')).to.equal('')
  })

  it('a card from before the rules goes with its turn’s answer, and is skipped with it', async () => {
    const [q, a] = oldTurn()
    const card = { _id: nextId(), sessionId: ROOM, orgId: ORG, messageType: 'tool_call', requestedBy: DANA, content: 'Which launch: web or mobile?', createdAt: T0 }
    const rows = [q, card, a]
    const before = await toDana(earlier, rows)
    expect(field(before[1], 'content'), 'given with its answer').to.equal('Which launch: web or mobile?')
    expect(field(before[2], 'content')).to.equal('Old: the launch moved.')
    const after = await toDana(session, rows)
    expect(field(after[1], 'content'), 'skipped with its answer').to.equal('')
    expect(field(after[2], 'content')).to.equal('')
    expect(field((await toDana(solo, rows))[1], 'content'), 'hers alone').to.equal('Which launch: web or mobile?')
  })

  it('another person’s answer from before the rules takes the same rule: given while every member could read it then, skipped once one joined after, given when the question replies to it', async () => {
    // Dana's old turn, in Carol's run: Carol could read the room then.
    const [q, a] = oldTurn()
    const toCarol = async (on: ReaderSession, opts: Record<string, unknown> = {}) =>
      (await includableRows(reader(CAROL), on, [q, a], { deps: world([q, a]).deps, ...opts }))[1]
    expect(await toCarol(earlier)).to.include({ content: 'Old: the launch moved.', _ref: a._id, _ver: 'legacy' })
    const skipped = await toCarol(session)
    expect(skipped).to.include({ content: '' })
    expect(skipped).to.not.have.property('_ref')
    expect(skipped).to.not.have.property('_ver')
    expect(await toCarol(session, { replyTargetId: String(a._id) })).to.include({ content: 'Old: the launch moved.', _ref: a._id })
  })
})

describe("the asker's own answer once she can no longer read what it was built on", () => {
  afterEach(() => {
    resetVisibility()
  })

  const EXPIRES = 1_900_000_000_000
  const waitingCall = {
    type: 'tool_call',
    toolCallId: 'call-w04',
    toolName: 'mcp_tickets_create_ticket',
    args: JSON.stringify({ title: 'The board file is R' }),
    status: 'awaiting_approval',
    approval: {
      approvalId: 'ap-w04',
      instanceId: 'inst-1',
      serverName: 'Tickets',
      toolName: 'create_ticket',
      kind: 'write',
      readOnly: false,
      restricted: true,
      canRemember: false,
      expiresAt: EXPIRES,
      arguments: { title: 'The board file is R' },
    },
  }
  /** Dana's run read `labelOver`'s sources and stopped on a card for a write, as W-04's does. */
  const heldOn = (labelOver: Record<string, unknown>) =>
    answer('I will open the ticket.\n\nWaiting for your approval to run create_ticket on Tickets.', { parts: [waitingCall, { type: 'text', content: 'I will open the ticket.' }] }, labelOver)
  /** The access service, now that Dana can no longer open `lost`. */
  const losing = (w: World, lost: string[]): World => {
    const before = w.deps.readable!
    w.deps.readable = async (who, ids, ...rest) => {
      const out = await before(who, ids, ...rest)
      if (who.userId !== DANA) return out
      return { ...out, readable: new Set([...out.readable].filter((id) => !lost.includes(id))) }
    }
    return w
  }
  type Row = Record<string, unknown>
  const modelOf = async (rows: ReaderRow[], w: World, extra: Record<string, unknown> = {}) =>
    (await includableRows(reader(DANA), session, rows, { deps: w.deps, ...extra })) as Row[]

  // Each way of losing a source reaches the check as one of these: the access service no longer opens a record or a
  // collection for her (access revoked, a team or group left, the collection unshared, the connector disconnected), or
  // an agent it ran is no longer hers to use. (A record deleted since counts as one she lost: see the describe
  // after this one.)
  const losses: Array<[string, () => { row: ReaderRow & Row; w: World }]> = [
    ['her access to the record revoked (or its team or group left)', () => {
      const row = answer('R says revenue grew.', {}, { direct: { records: [R] } })
      return { row, w: losing(world([row]), [R]) }
    }],
    ['its collection unshared or its connector disconnected', () => {
      const row = answer('The board pack says revenue grew.', {}, { direct: { nodes: ['kb-board'] } })
      const w = world([row])
      w.deps.readable = async (_who, ids) => ({ readable: new Set(), asked: new Set(ids), deleted: new Set(), failed: false, validUntil: Date.now() + 30_000 })
      return { row, w }
    }],
    ['an agent it ran no longer hers to use', () => {
      const row = answer('Via the agent.', {}, { direct: { agents: [{ key: 'agent-1', kind: 'config' }] } })
      return { row, w: world([row], { agents: { 'agent-1': [] } }) }
    }],
  ]

  for (const [how, make] of losses) {
    it(`${how}: still shown to her, and her model is given none of it, not even when she replies to it`, async () => {
      const { row, w } = make()
      const q = question('What did it say?')
      // The display rule stands: no label hides her own answer from her.
      expect((await verdictsFor(DANA, [row], w)).get(String(row._id))).to.include({ verdict: 'visible', basis: 'asker' })
      for (const extra of [{}, { replyTargetId: String(row._id) }]) {
        const [, given] = await modelOf([q, row], w, extra)
        expect(given, JSON.stringify(extra)).to.include({ content: '' }).and.not.have.property('_ref')
      }
    })
  }

  describe('a follow-up of hers built on her own answer whose source she lost', () => {
    /** Her later answer, given `on` as text, with a card of its own run. */
    const followUp = (on: ReaderRow & Row, text = 'As I said, R says revenue grew.') => {
      const runId = nextId()
      const t = answer(text, { runId }, { parents: [{ id: on._id, ver: on.labelVer, mode: 'text' }] })
      const card = { _id: nextId(), sessionId: ROOM, messageType: 'tool_call', requestedBy: DANA, content: 'card: create_ticket "R says revenue grew"', runId }
      return { t, card }
    }

    for (const [how, make] of losses) {
      it(`${how}: her follow-up and its card reach no model, not even when she replies to it`, async () => {
        const { row: a, w } = make()
        const { t, card } = followUp(a)
        const rows = [question('What did it say?'), a, question('And so?'), card, t]
        for (const r of [t, card]) w.store.set(String(r._id), r)
        for (const extra of [{}, { replyTargetId: String(t._id) }]) {
          const given = await modelOf(rows, w, extra)
          const of = (r: { _id?: unknown }) => given.find((m) => String(m._id) === String(r._id))
          expect(of(t), JSON.stringify(extra)).to.include({ content: '' }).and.not.have.property('_ref')
          expect(of(card), JSON.stringify(extra)).to.not.include({ content: card.content })
        }
      })
    }

    it('however deep: a follow-up of a follow-up of the lost answer reaches no model when she replies to it', async () => {
      const a = answer('R says revenue grew.', {}, { direct: { records: [R] } })
      const { t: t1 } = followUp(a)
      const { t: t2 } = followUp(t1, 'So revenue grew, as I said twice.')
      const rows = [a, t1, t2]
      const given = await modelOf(rows, losing(world(rows), [R]), { replyTargetId: String(t2._id) })
      for (const r of [t1, t2]) {
        expect(given.find((m) => String(m._id) === String(r._id)), String(r._id)).to.include({ content: '' }).and.not.have.property('_ref')
      }
    })

    it('the control: while she can still open R, her follow-up goes to her model whole and sealed', async () => {
      const a = answer('R says revenue grew.', {}, { direct: { records: [R] } })
      const { t, card } = followUp(a)
      const rows = [a, card, t]
      const given = await modelOf(rows, world(rows))
      expect(given.find((m) => String(m._id) === String(t._id))).to.include({ content: t.content, _ref: String(t._id) })
      expect(given.find((m) => String(m._id) === card._id)).to.include({ content: card.content })
    })

    it('one built on an answer of hers that is hidden only for what that one was built on still goes when she replies to it', async () => {
      const other = answer('Carol: R says.', {}, { direct: { records: [R] } }, CAROL)
      const a = answer('Carol says R says.', {}, { parents: [{ id: other._id, ver: other.labelVer, mode: 'text' }] })
      const { t } = followUp(a)
      const rows = [other, a, t]
      const w = losing(world(rows), [R])
      const [, , quiet] = await modelOf(rows, w)
      expect(quiet).to.include({ content: '' })
      const [, , replied] = await modelOf(rows, w, { replyTargetId: String(t._id) })
      expect(replied).to.include({ content: t.content, _ref: String(t._id) })
    })
  })

  it('a card whose answer the history does not hold goes with that answer as stored: blank once she lost its source', async () => {
    const runId = nextId()
    const a = answer('R says revenue grew.', { runId }, { direct: { records: [R] } })
    const card = { _id: nextId(), sessionId: ROOM, messageType: 'tool_call', requestedBy: DANA, content: 'card: create_ticket "R says revenue grew"', runId }
    const rows = [question('What does R say?'), card]
    const of = (given: Row[]) => given.find((m) => String(m._id) === card._id)
    expect(of(await modelOf(rows, world([a, card])))).to.include({ content: card.content })
    expect(of(await modelOf(rows, losing(world([a, card]), [R])))).to.not.include({ content: card.content })
  })

  it('the control: while she can open it, her own answer goes to her model whole and sealed', async () => {
    const row = answer('R says revenue grew.', {}, { direct: { records: [R] } })
    const [given] = await modelOf([row], world([row]))
    expect(given).to.include({ content: 'R says revenue grew.', _ref: String(row._id) })
  })

  describe('a call held on her card (W-04: approving after access is gone runs nothing)', () => {
    it('the control: while she can open R, the card row goes sealed, so Allow carries on its run', async () => {
      const card = heldOn({ direct: { records: [R] } })
      const [given] = await modelOf([card], world([card]), { replyTargetId: String(card._id) })
      expect(given).to.include({ _ref: String(card._id) })
    })

    it('once R is taken away, the card row goes with nothing and no seal, though the approval names it', async () => {
      const card = heldOn({ direct: { records: [R] } })
      const w = losing(world([card]), [R])
      const [given] = await modelOf([card], w, { replyTargetId: String(card._id) })
      expect(given).to.not.have.property('_ref')
      expect(given).to.include({ content: '', _withheld: true })
      expect(given?.parts).to.deep.equal([])
    })

    it('when the check cannot confirm her access now, the card row goes with nothing: decided on current access only', async () => {
      const card = heldOn({ direct: { records: [R] } })
      const [given] = await modelOf([card], world([card], { fail: true }), { replyTargetId: String(card._id) })
      expect(given).to.not.have.property('_ref')
    })

    it('built on another answer she can no longer read: the card row goes with nothing, though she replies to it', async () => {
      const other = answer('Carol: R says.', {}, { direct: { records: [R] } }, CAROL)
      const card = heldOn({ parents: [{ id: other._id, ver: other.labelVer, mode: 'text' }] })
      const w = losing(world([other, card]), [R])
      const [, given] = await modelOf([other, card], w, { replyTargetId: String(card._id) })
      expect(given).to.not.have.property('_ref')
    })
  })

  it('a card that names no run goes with its turn: blank beside an answer her model is given none of, kept beside one it is', async () => {
    const runless = () => ({ _id: nextId(), sessionId: ROOM, messageType: 'tool_call', requestedBy: DANA, content: 'card: create_ticket "The board file is R"' })
    const q1 = question('What does R say?')
    const before = runless()
    const lost = answer('R says revenue grew.', {}, { direct: { records: [R] } })
    const after = runless()
    const q2 = question('And the public plan?')
    const kept = runless()
    const fine = answer('The plan is public.', {}, { direct: { records: [] } })
    const rows = [q1, before, lost, after, q2, kept, fine]
    const given = await modelOf(rows, losing(world(rows), [R]))
    const byId = (row: { _id: unknown }) => given.find((m) => String(m._id) === String(row._id))
    for (const card of [before, after]) {
      expect(byId(card), card._id).to.not.include({ content: card.content })
    }
    expect(byId(kept)).to.include({ content: kept.content })
  })

  it('a reply to a card in the same turn (`Tool approval:`) does not start it over: a runless card after it stays blank', async () => {
    const runless = () => ({ _id: nextId(), sessionId: ROOM, messageType: 'tool_call', requestedBy: DANA, content: 'card: create_ticket "The board file is R"' })
    const q1 = question('What does R say?')
    const lost = answer('R says revenue grew.', {}, { direct: { records: [R] } })
    const reply = question('Tool approval: allow')
    const after = runless()
    const fine = answer('The ticket is filed.', {}, { direct: { records: [] } })
    const rows = [q1, lost, reply, after, fine]
    const given = await modelOf(rows, losing(world(rows), [R]))
    const card = given.find((m) => String(m._id) === after._id)
    expect(card).to.not.include({ content: after.content })
  })

  it('a question of her own that only opens like an approval starts a turn: the card after it goes with that turn', async () => {
    const runless = () => ({ _id: nextId(), sessionId: ROOM, messageType: 'tool_call', requestedBy: DANA, content: 'card: create_ticket "Q3 sign-off"' })
    const q1 = question('What does R say?')
    const lost = answer('R says revenue grew.', {}, { direct: { records: [R] } })
    const own = question('Tool approval: who signs off on the Q3 plan?')
    const card = runless()
    const fine = answer('Priya signs off.', {}, { direct: { records: [] } })
    const rows = [q1, lost, own, card, fine]
    const given = await modelOf(rows, losing(world(rows), [R]))
    expect(given.find((m) => String(m._id) === card._id)).to.include({ content: card.content })
  })
})

describe('the asker\'s own answer once a source it used is deleted: given to no model, as a lost one', () => {
  afterEach(() => {
    resetVisibility()
  })

  const PROJECT = 'a0000000000000000000000a'
  type Row = Record<string, unknown>
  const modelOf = async (rows: ReaderRow[], w: World, extra: Record<string, unknown> = {}) =>
    (await includableRows(reader(DANA), session, rows, { deps: w.deps, ...extra })) as Row[]
  const perRecordView = async <M extends object>(rows: M[]): Promise<M[]> => rows
  const shownTo = async (who: string, row: ReaderRow, w: World) =>
    ((await readerView(reader(who), session, [row], { deps: w.deps, member: true, perRecordView })).rows[0] as Row).content
  /** The project deleted, for anyone who asks. */
  const projectGone = (rows: ReaderRow[]): World => {
    const w = world(rows)
    w.deps.canReadProject = async (_who, pid) => (pid === PROJECT ? 'deleted' : undefined)
    return w
  }
  /** The access service, now that Dana can no longer open `lost` (still there). */
  const losing = (w: World, lost: string[]): World => {
    const before = w.deps.readable!
    w.deps.readable = async (who, ids, ...rest) => {
      const out = await before(who, ids, ...rest)
      if (who.userId !== DANA) return out
      return { ...out, readable: new Set([...out.readable].filter((id) => !lost.includes(id))) }
    }
    return w
  }
  const waitingCall = {
    type: 'tool_call',
    toolCallId: 'call-del',
    toolName: 'mcp_tickets_create_ticket',
    args: JSON.stringify({ title: 'The board file is R' }),
    status: 'awaiting_approval',
    approval: {
      approvalId: 'ap-del',
      instanceId: 'inst-1',
      serverName: 'Tickets',
      toolName: 'create_ticket',
      kind: 'write',
      readOnly: false,
      restricted: true,
      canRemember: false,
      expiresAt: 1_900_000_000_000,
      arguments: { title: 'The board file is R' },
    },
  }
  const heldOn = (labelOver: Record<string, unknown>) =>
    answer('I will open the ticket.\n\nWaiting for your approval to run create_ticket on Tickets.', { parts: [waitingCall, { type: 'text', content: 'I will open the ticket.' }] }, labelOver)

  const deletions: Array<[string, () => { row: ReaderRow & Row; w: World }, 'asker' | 'label']> = [
    ['a record it read, deleted since', () => {
      const row = answer('R says revenue grew.', {}, { direct: { records: [R] } })
      return { row, w: world([row], { deleted: [R] }) }
    }, 'asker'],
    ['one of the records it read deleted since, the other still hers', () => {
      const row = answer('R and R2 say revenue grew.', {}, { direct: { records: [R, R2] } })
      return { row, w: world([row], { deleted: [R] }) }
    }, 'asker'],
    ["its project's instructions, the project deleted since", () => {
      const row = answer('Three short bullets, as the project asks.', {}, { direct: { projects: [PROJECT] } })
      return { row, w: projectGone([row]) }
    }, 'label'],
  ]

  for (const [how, make, basis] of deletions) {
    it(`${how}: her model is given none of it, not even when she replies to it`, async () => {
      const { row, w } = make()
      const q = question('What did it say?')
      // For display, a deleted record leaves it to the per-record view (here one that lets everything through).
      expect((await verdictsFor(DANA, [row], w)).get(String(row._id))).to.include({ verdict: 'visible', basis })
      expect(await shownTo(DANA, row, w)).to.equal(row.content)
      for (const extra of [{}, { replyTargetId: String(row._id) }]) {
        const [, given] = await modelOf([q, row], w, extra)
        expect(given, JSON.stringify(extra)).to.include({ content: '' }).and.not.have.property('_ref')
      }
      // Nobody else's view changes: still hidden, a source it used deleted.
      expect((await verdictsFor(CAROL, [row], w)).get(String(row._id))).to.include({ verdict: 'hidden', reason: 'deleted' })
    })
  }

  it('the control: with nothing deleted, her own answer goes to her model whole and sealed', async () => {
    const row = answer('R says revenue grew.', {}, { direct: { records: [R] } })
    const [given] = await modelOf([row], world([row]))
    expect(given).to.include({ content: 'R says revenue grew.', _ref: String(row._id) })
  })

  it('a call held on her card over a record deleted since: the card row goes with nothing and no seal, so Allow runs nothing', async () => {
    const card = heldOn({ direct: { records: [R] } })
    const control = await modelOf([card], world([card]), { replyTargetId: String(card._id) })
    expect(control[0]).to.include({ _ref: String(card._id) })
    const [given] = await modelOf([card], world([card], { deleted: [R] }), { replyTargetId: String(card._id) })
    expect(given).to.not.have.property('_ref')
    expect(given).to.include({ content: '', _withheld: true })
    expect(given?.parts).to.deep.equal([])
  })

  describe('a record whose check fails (the access service errs or times out) counts as lost, never as readable', () => {
    /** The access service fails for Dana's records: nothing settled, as on a 5xx or a timeout. */
    const failing = (w: World): World => {
      const before = w.deps.readable!
      w.deps.readable = async (who, ids, ...rest) =>
        who.userId === DANA
          ? { readable: new Set(), asked: new Set(), deleted: new Set(), failed: true, validUntil: Date.now() + 5000 }
          : before(who, ids, ...rest)
      return w
    }

    it('her own answer: still shown to her, and her model is given none of it, not even when she replies to it', async () => {
      const row = answer('R says revenue grew.', {}, { direct: { records: [R] } })
      const w = failing(world([row]))
      const q = question('What did it say?')
      expect((await verdictsFor(DANA, [row], w)).get(String(row._id))).to.include({ verdict: 'visible', basis: 'asker' })
      for (const extra of [{}, { replyTargetId: String(row._id) }]) {
        const [, given] = await modelOf([q, row], w, extra)
        expect(given, JSON.stringify(extra)).to.include({ content: '' }).and.not.have.property('_ref')
      }
    })

    it('her follow-up built on it goes to her model as one built on a lost answer does', async () => {
      const make = () => {
        const a = answer('R says revenue grew.', {}, { direct: { records: [R] } })
        const t1 = answer('As I said, revenue grew.', {}, { parents: [{ id: a._id, ver: a.labelVer, mode: 'text' }] })
        return [a, t1]
      }
      for (const replyTo of [undefined, 1]) {
        const failedRows = make()
        const lostRows = make()
        const extra = (rows: ReaderRow[]) => (replyTo === undefined ? {} : { replyTargetId: String(rows[replyTo]?._id) })
        const failed = await modelOf(failedRows, failing(world(failedRows)), extra(failedRows))
        const lost = await modelOf(lostRows, losing(world(lostRows), [R]), extra(lostRows))
        const shape = (rows: Row[]) => rows.map((m) => ({ content: m.content, sealed: m._ref !== undefined }))
        expect(shape(failed), String(replyTo)).to.deep.equal(shape(lost))
        expect(failed[0]).to.include({ content: '' })
        // Directly, not only as the lost case: the follow-up reaches no model either, even when she replies to it.
        expect(failed[1], String(replyTo)).to.include({ content: '' }).and.not.have.property('_ref')
      }
    })

    it("someone else's answer it fails for still goes to her model as nothing, as before", async () => {
      const row = answer('Carol: R says.', {}, { direct: { records: [R] } }, CAROL)
      const [given] = await modelOf([row], failing(world([row])))
      expect(given).to.include({ content: '' }).and.not.have.property('_ref')
    })
  })

  it('a deleted record goes to her model exactly as one she lost access to, follow-ups and cards included', async () => {
    const make = () => {
      const a = answer('R says revenue grew.', {}, { direct: { records: [R] } })
      const t1 = answer('As I said, revenue grew.', {}, { parents: [{ id: a._id, ver: a.labelVer, mode: 'text' }] })
      const card = heldOn({ parents: [{ id: a._id, ver: a.labelVer, mode: 'text' }] })
      const fine = answer('The plan is public.', {}, { direct: { records: [] } })
      return [question('What does R say?'), a, question('So?'), t1, question('Open a ticket'), card, question('And the plan?'), fine]
    }
    // What each row gives the model: its text, whether it is sealed (so a call may carry on), whether it is withheld.
    const strip = (rows: Row[]) =>
      rows.map((m) => ({ content: m.content, sealed: m._ref !== undefined, withheld: m._withheld === true, parts: Array.isArray(m.parts) ? m.parts.length : undefined }))
    for (const replyTo of [undefined, 1, 3, 5]) {
      const deletedRows = make()
      const lostRows = make()
      const extra = (rows: ReaderRow[]) => (replyTo === undefined ? {} : { replyTargetId: String(rows[replyTo]?._id) })
      const deleted = await modelOf(deletedRows, world(deletedRows, { deleted: [R] }), extra(deletedRows))
      const lost = await modelOf(lostRows, losing(world(lostRows), [R]), extra(lostRows))
      expect(strip(deleted), String(replyTo)).to.deep.equal(strip(lost))
      // Her first answer, built on R, reaches no model in either case; nor does her follow-up on it, replied to or not.
      expect(deleted[1]).to.include({ content: '' })
      expect(deleted[3], String(replyTo)).to.include({ content: '' }).and.not.have.property('_ref')
    }
  })
})

describe("the asker's own model where what her earlier answer read cannot be told, or is lost below someone else's answer", () => {
  afterEach(() => {
    resetVisibility()
  })

  type Row = Record<string, unknown>
  const modelOf = async (rows: ReaderRow[], w: World, extra: Record<string, unknown> = {}) =>
    (await includableRows(reader(DANA), session, rows, { deps: w.deps, ...extra })) as Row[]
  const of = (given: Row[], row: Row) => given.find((m) => String(m._id) === String(row._id))
  const onText = (row: ReaderRow & Row, ver = row.labelVer) => ({ parents: [{ id: row._id, ver, mode: 'text' }] })
  /** Two answers given each other: no closure can be made, so the whole read goes by the walk. */
  const loop = (): Array<ReaderRow & Row> => {
    const x = answer('Carol: x.', {}, {}, CAROL)
    const y = answer('Carol: y.', {}, onText(x), CAROL)
    ;(x.provenance as Row).parents = [{ id: y._id, ver: y.labelVer, mode: 'text' }]
    return [x, y]
  }
  const MODES: Array<[string, () => Array<ReaderRow & Row>]> = [['closures', () => []], ['the walk', loop]]

  for (const [mode, extraRows] of MODES) {
    describe(`read by ${mode}`, () => {
      it('her follow-up on a version of her own answer whose label has left the row reaches no model, not even when she replies to it', async () => {
        const a = answer('R says revenue grew.', {}, { direct: { records: [R] } })
        // Built on a version of `a` that twenty later ones pushed out of its archive: what that one read is gone.
        const t = answer('As I said, revenue grew.', {}, onText(a, nextId()))
        const rows = [...extraRows(), a, t]
        const w = world(rows)
        // Display is unchanged: she still sees it.
        expect((await verdictsFor(DANA, [t], w)).get(String(t._id))).to.include({ verdict: 'visible' })
        for (const extra of [{}, { replyTargetId: String(t._id) }]) {
          expect(of(await modelOf(rows, w, extra), t), JSON.stringify(extra)).to.include({ content: '' }).and.not.have.property('_ref')
        }
        // The control: built on the version still there, it goes whole and sealed.
        const t2 = answer('As I said, revenue grew.', {}, onText(a))
        const rows2 = [...extraRows(), a, t2]
        expect(of(await modelOf(rows2, world(rows2)), t2)).to.include({ content: t2.content, _ref: String(t2._id) })
      })

      it("Dana's answer read R, Carol's was built on it, Dana's follow-up on Carol's: R deleted, the follow-up reaches no model when she replies to it", async () => {
        const a = answer('R says revenue grew.', {}, { direct: { records: [R] } })
        const b = answer('Carol: building on that, revenue grew.', {}, onText(a), CAROL)
        const t = answer('So revenue grew.', {}, onText(b))
        const rows = [...extraRows(), a, b, t]
        const given = await modelOf(rows, world(rows, { deleted: [R] }), { replyTargetId: String(t._id) })
        expect(of(given, t)).to.include({ content: '' }).and.not.have.property('_ref')
      })

      it("only Carol's answer read R: R deleted, Dana's follow-up on it still goes when she replies to it", async () => {
        const a = answer('Revenue is up.', {}, { direct: { records: [] } })
        const b = answer('Carol: R says revenue grew.', {}, { direct: { records: [R] }, ...onText(a) }, CAROL)
        const t = answer('So revenue grew.', {}, onText(b))
        const rows = [...extraRows(), a, b, t]
        const w = world(rows, { deleted: [R] })
        expect(of(await modelOf(rows, w), t)).to.include({ content: '' })
        expect(of(await modelOf(rows, w, { replyTargetId: String(t._id) }), t)).to.include({ content: t.content, _ref: String(t._id) })
      })
    })
  }

  it('an earlier answer of hers whose sources are past what a closure keeps: a follow-up on it reaches no model when one is deleted, even replied to', async () => {
    const many = Array.from({ length: 50_000 }, (_, i) => `rec-many-${String(i)}`)
    const a = answer('Everything says revenue grew.', {}, { direct: { records: [R, ...many] } })
    const t = answer('As I said, revenue grew.', {}, onText(a))
    const rows = [a, t]
    const w = world(rows)
    w.deps.readable = async (_who, ids) => ({
      readable: new Set(ids.filter((id) => id !== R)),
      asked: new Set(ids),
      deleted: new Set(ids.filter((id) => id === R)),
      failed: false,
      validUntil: Date.now() + 30_000,
    })
    const given = await modelOf(rows, w, { replyTargetId: String(t._id) })
    expect(of(given, t)).to.include({ content: '' }).and.not.have.property('_ref')
  })

  describe('past what a closure keeps, a file or a shared answer it dropped still counts against her own model', () => {
    const many = Array.from({ length: 50_000 }, (_, i) => `rec-many-${String(i)}`)
    /** Carol's answer over `records`, given `parents`; Dana's follow-up on it, as text. */
    const chain = (records: string[], parents: unknown[]) => {
      const b = answer('Carol: everything says revenue grew.', {}, { direct: { records }, parents }, CAROL)
      const t = answer('So revenue grew.', {}, onText(b))
      return { b, t }
    }
    const readsAll = (w: World): World => {
      w.deps.readable = async (_who, ids) => ({
        readable: new Set(ids.filter((id) => id !== R)),
        asked: new Set(ids),
        deleted: new Set(ids.filter((id) => id === R)),
        failed: false,
        validUntil: Date.now() + 30_000,
      })
      return w
    }
    const cases: Array<[string, () => { first: ReaderRow & Row; parent: unknown }]> = [
      ['a file her run wrote from R', () => {
        const runId = nextId()
        const first = answer('R says revenue grew.', { runId }, { direct: { records: [R] } })
        return { first, parent: { id: '', ver: '', mode: 'full', artifactId: 'art-r', runId } }
      }],
      ['her answer over R, shared then (with others, not her) and given as text', () => {
        const a = answer('R says revenue grew.', {}, { direct: { records: [R] } })
        const first = { ...a, consent: { by: DANA, at: T1, ver: a.labelVer, scope: 'people' } }
        return { first, parent: { id: first._id, ver: first.labelVer, mode: 'text' } }
      }],
    ]
    for (const [what, make] of cases) {
      for (const capped of [false, true]) {
        it(`${what}, R deleted, ${capped ? 'past the cap' : 'under it'}: her follow-up reaches no model when she replies to it`, async () => {
          const { first, parent } = make()
          const { b, t } = chain(capped ? [R2, ...many] : [R2], [parent])
          const rows = [first, b, t]
          const given = await modelOf(rows, readsAll(world(rows)), { replyTargetId: String(t._id) })
          expect(of(given, t)).to.include({ content: '' }).and.not.have.property('_ref')
        })
      }
    }
  })

  it('a call waiting on her card: one clock decides both its answer and the card, however the approval runs out mid-read', async () => {
    const EXPIRES = 1_900_000_000_000
    const runId = nextId()
    const waiting = {
      type: 'tool_call',
      toolCallId: 'call-clock',
      toolName: 'mcp_tickets_create_ticket',
      args: '{}',
      status: 'awaiting_approval',
      approval: { approvalId: 'ap-clock', instanceId: 'inst-1', serverName: 'Tickets', toolName: 'create_ticket', kind: 'write', readOnly: false, restricted: true, canRemember: false, expiresAt: EXPIRES, arguments: {} },
    }
    // A label her answer is not judged by (`basis` is not `label`): the card's wait alone decides.
    const held = answer('I will open the ticket.', { runId, parts: [waiting, { type: 'text', content: 'I will open the ticket.' }] }, { complete: false, incomplete: ['untagged_prompt_part:tool'] })
    const card = { _id: nextId(), sessionId: ROOM, messageType: 'tool_call', requestedBy: DANA, content: 'card: create_ticket', runId }
    const rows = [question('Open a ticket'), held, card]
    // How often the read asks the clock, then every point at which the approval could run out between two asks.
    let calls = 0
    await modelOf(rows, world(rows), { deps: { ...world(rows).deps, now: () => { calls += 1; return EXPIRES - 1 } } })
    expect(calls).to.be.greaterThan(0)
    for (let flip = 0; flip <= calls; flip += 1) {
      let asked = 0
      const now = () => (asked++ < flip ? EXPIRES - 1 : EXPIRES + 1)
      const w = world(rows)
      const given = await modelOf(rows, w, { deps: { ...w.deps, now } })
      const answerGoes = of(given, held)?._ref !== undefined
      const cardGoes = (of(given, card) as Row | undefined)?.content === card.content
      expect(answerGoes, `flip ${String(flip)}`).to.equal(cardGoes)
    }
    // And each side of the end on its own: still waiting, both are withheld; at the end (expired), both go.
    for (const [now, goes] of [[EXPIRES - 1, false], [EXPIRES, true]] as const) {
      const w = world(rows)
      const given = await modelOf(rows, w, { deps: { ...w.deps, now: () => now } })
      expect(of(given, held), `answer at ${String(now)}`).to.include(goes ? { content: held.content, _ref: String(held._id) } : { content: '' })
      expect(of(given, card)?.content, `card at ${String(now)}`).to.equal(goes ? card.content : '')
    }
  })
})

describe("a service agent's answer its label decides, read by another member: what its asker brought", () => {
  const D = 'rec-D'
  const agentChat: ReaderSession = { ...session, agentKey: 'svc' }
  const plain = { ...question('What does it say?'), seq: 1 }
  const named = { ...plain, appliedFilters: { records: [{ id: D, name: 'D', nodeType: 'record', mentioned: true }] } }
  const steered = { type: 'user_input', content: 'Use this too', messageSeq: 1, runId: 'run-1', attachments: [{ recordId: D, recordName: 'd.pdf' }] }
  const read = { recordIds: [D], complete: true, asAgent: true }
  const given = { recordIds: [], complete: true }
  /** Dana's answer, read as the agent: its label names the agent and what it read as itself, which no reader is asked about. */
  const sa = (over: Record<string, unknown> = {}, direct: Record<string, unknown> = {}) =>
    answer('D says so.', { seq: 2, sourcesRead: read, sourcesGiven: given, ...over }, { direct: { agents: [{ key: 'svc', kind: 'service' }], saVrids: [D], ...direct }, tagset: 2 })

  afterEach(() => {
    setConversationRepository()
    resetVisibility()
  })

  /** How the last of `rows` stands for Bob: `visible`, `hidden`, or `unchecked` while it can't be told. */
  const seen = async (rows: Array<ReaderRow & Record<string, unknown>>, agent: 'open' | 'closed' | 'down', opens = false) => {
    const w = world(rows, { agents: { svc: [DANA, BOB] }, service: ['svc'] })
    const known = newReadable()
    known.asked.add(`i:${D}`)
    if (opens) known.ids.add(D)
    const asAgent = newReadable()
    if (agent === 'down') asAgent.unsettled = new Set([`i:${D}`])
    else asAgent.asked.add(`i:${D}`)
    if (agent === 'open') asAgent.ids.add(D)
    known.asAgents = new Map([['svc', asAgent]])
    const view = await readerView(reader(BOB), agentChat, rows, { deps: w.deps, member: true, known, perRecordFor: unlabelledAnswers })
    const verdict = view.verdicts.get(String(rows.at(-1)?._id))?.verdict
    expect((view.rows.at(-1) as { content?: string }).content === 'D says so.').to.equal(verdict === 'visible')
    return verdict
  }

  const cases: Array<[string, () => Array<ReaderRow & Record<string, unknown>>]> = [
    ['a source named with @', () => [named, sa()]],
    ['a file sent while the agent answered', () => [plain, sa({ parts: [steered, { type: 'text', content: 'D says so.' }] })]],
    ['a file of a question, for an answer made from the one that read it', () => {
      const filed = { ...plain, attachments: [{ recordId: D, recordName: 'd.pdf' }] }
      const first = sa()
      const kept = { ...given, recordIds: [D], asAgents: [{ agentKey: 'svc', recordIds: [D] }] }
      return [filed, first, { ...question('Again?'), seq: 3 }, answer('D says so.', { seq: 4, sourcesRead: given, sourcesGiven: kept }, { direct: { agents: [{ key: 'svc', kind: 'service' }] }, parents: [{ id: first._id, ver: first.labelVer, mode: 'text' }], tagset: 2 })]
    }],
  ]
  for (const [what, rows] of cases) {
    it(`${what}: shown while the agent or the reader can open it, closed once neither can`, async () => {
      expect(await seen(rows(), 'closed')).to.equal('hidden')
      expect(await seen(rows(), 'open')).to.equal('visible')
      expect(await seen(rows(), 'closed', true)).to.equal('visible')
      expect(await seen(rows(), 'down')).to.equal('unchecked')
    })
  }

  it('the same where the question is on an earlier page', async () => {
    const listMessages = async () => [{ dto: named }]
    setConversationRepository({ listMessages, listLabelledAnswers: answersWithoutLabels, listRedactedRecordIds: async () => [] } as never)
    expect(await seen([sa()], 'closed')).to.equal('hidden')
    expect(await seen([sa()], 'open')).to.equal('visible')
    expect(await seen([sa()], 'closed', true)).to.equal('visible')
    setConversationRepository({ listMessages: async () => Promise.reject(new Error('down')), listLabelledAnswers: answersWithoutLabels, listRedactedRecordIds: async () => [] } as never)
    expect(await seen([sa()], 'closed')).to.equal('unchecked')
  })

  it('a file uploaded to the chat, or a record the label names, is left to the label', async () => {
    const filed = { ...plain, attachments: [{ recordId: D, recordName: 'd.pdf' }] }
    const upload = { chat: [{ conversationId: ROOM, recordId: D }], saVrids: [] }
    expect(await seen([filed, sa({}, upload)], 'closed')).to.equal('visible')
    // The label asks this reader about a record it names.
    OPENS[BOB] = [D]
    try {
      expect(await seen([named, sa({}, { records: [D] })], 'closed')).to.equal('visible')
    } finally {
      OPENS[BOB] = []
    }
    // One its asker did not bring is the agent's alone.
    setConversationRepository({ listMessages: async () => [], listLabelledAnswers: answersWithoutLabels, listRedactedRecordIds: async () => [] } as never)
    expect(await seen([plain, sa({}, upload)], 'closed')).to.equal('hidden')
  })

  describe('a record its run read beside the one it cites', () => {
    const CITED = 'rec-cited'
    const both = { ...read, recordIds: [CITED, D] }
    const citing = (over: Record<string, unknown> = {}) =>
      sa({ sourcesRead: both, citations: [{ citationData: { metadata: { recordId: CITED } } }], ...over }, { saVrids: [CITED, D] })
    /** How the last of `rows` stands for a reader who opens nothing; the agent opens what it cites, and D as said. */
    const standing = async (who: string, rows: Array<ReaderRow & Record<string, unknown>>, d: 'open' | 'closed' | 'deleted') => {
      setConversationRepository({ listMessages: async () => [], listLabelledAnswers: answersWithoutLabels, listRedactedRecordIds: async () => [] } as never)
      const w = world(rows, { agents: { svc: [DANA, BOB] }, service: ['svc'] })
      const [known, asAgent] = [newReadable(), newReadable()]
      for (const one of [known, asAgent]) {
        for (const id of [CITED, D]) one.asked.add(`i:${id}`)
        if (d === 'deleted') one.deleted = new Set([D])
      }
      asAgent.ids.add(CITED)
      if (d === 'open') asAgent.ids.add(D)
      known.asAgents = new Map([['svc', asAgent]])
      const view = await readerView(reader(who), agentChat, rows, { deps: w.deps, member: true, known, perRecordFor: unlabelledAnswers })
      const last = view.rows.at(-1) as { answerHidden?: unknown }
      const verdict = view.verdicts.get(String(rows.at(-1)?._id))?.verdict
      return verdict === 'visible' && last.answerHidden === undefined ? 'shown' : 'hidden'
    }

    for (const [what, over] of [['names its asker', {}], ['names nobody', { requestedBy: undefined }]] as const) {
      it(`counts for another reader also when it is deleted, and for its asker only while it is there (an answer that ${what})`, async () => {
        const states = async (who: string) => [
          await standing(who, [plain, citing(over)], 'open'),
          await standing(who, [plain, citing(over)], 'closed'),
          await standing(who, [plain, citing(over)], 'deleted'),
        ]
        expect(await states(BOB)).to.deep.equal(['shown', 'hidden', 'hidden'])
        expect(await states(DANA)).to.deep.equal(['shown', 'hidden', 'shown'])
      })
    }

    it('counts for another reader of what its asker brought, and of an answer built on it, also when it is deleted', async () => {
      const first = citing()
      const kept = { ...given, asAgents: [{ agentKey: 'svc', recordIds: [CITED], read: [D] }] }
      const next = answer('D says so.', { seq: 4, sourcesRead: given, sourcesGiven: kept }, { direct: { agents: [{ key: 'svc', kind: 'service' }] }, parents: [{ id: first._id, ver: first.labelVer, mode: 'text' }], tagset: 2 })
      for (const rows of [[named, citing()], [plain, first, { ...question('Again?'), seq: 3 }, next]]) {
        expect(await standing(BOB, rows, 'open')).to.equal('shown')
        expect(await standing(BOB, rows, 'deleted')).to.equal('hidden')
      }
    })

    it('leaves an answer its removal cleared whole as it was, for every reader', async () => {
      const cleared = answer('', { seq: 2, sourcesRead: both, sourcesGiven: given, parts: [], citations: [], sourceRemoved: true }, { direct: { agents: [{ key: 'svc', kind: 'service' }], saVrids: [CITED, D] }, tagset: 2 })
      for (const who of [BOB, DANA]) expect(await standing(who, [plain, cleared], 'deleted'), who).to.equal('shown')
    })
  })
})
