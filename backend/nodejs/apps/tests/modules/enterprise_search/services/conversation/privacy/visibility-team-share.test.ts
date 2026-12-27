import { expect } from 'chai'
import {
  configureVisibility,
  consentCovers,
  resetVisibility,
  TEAM_MEMBERSHIP,
  teamMembershipOf,
  teamWaysOf,
  visibleRows,
  type ReaderRow,
  type ReaderSession,
  type VisibilityDeps,
} from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { VerdictStore } from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/verdict-store'
import { labelContentHash } from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/label'

/**
 * A share with someone in the chat through a team alone records the team rows they were in through, and covers them
 * while one of those rows is still there: once they lose the chat and come back another way (the team added again,
 * another team), it is over, as it is for someone removed and added back by name (review finding 8).
 */

const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const ROOM = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const ALICE = 'a00000000000000000000001'
const BOB = 'b00000000000000000000002'
const SALES = 'c00000000000000000000003'
const OPS = 'c00000000000000000000004'
const RECORD = 'r-only-alice'

const T1 = new Date('2026-10-01T10:00:00Z')
const T2 = new Date('2026-10-05T10:00:00Z')
const T3 = new Date('2026-10-06T10:00:00Z')

const chatWith = (...teams: Array<{ teamId: string; addedAt: Date }>): ReaderSession => ({
  _id: ROOM,
  orgId: ORG,
  userId: ALICE,
  sharedWith: teams.map((t) => ({ teamId: t.teamId, accessLevel: 'read', addedAt: t.addedAt })),
})

const DIRECT_KEYS = ['records', 'vrids', 'nodes', 'saVrids', 'personal', 'agents', 'chat', 'projects', 'marks']

const answer = (memberSince: string): ReaderRow & Record<string, unknown> => {
  const labelVer = 'f00000000000000000000001'
  const content = 'Built on a file only Alice opens.'
  const parts = [{ type: 'text', content }]
  return {
    _id: 'e00000000000000000000001',
    sessionId: ROOM,
    orgId: ORG,
    messageType: 'bot_response',
    requestedBy: ALICE,
    content,
    parts,
    labelVer,
    provenance: {
      v: 5,
      ver: labelVer,
      contentHash: labelContentHash(content, parts),
      direct: { ...Object.fromEntries(DIRECT_KEYS.map((k) => [k, []])), records: [RECORD] },
      parents: [],
      complete: true,
      tagset: 2,
      pub: false,
    },
    consent: { by: ALICE, at: T2, ver: labelVer, scope: 'people' },
    consentTo: [{ userId: BOB, memberSince }],
    createdAt: T1,
  }
}

const deps = (row: ReaderRow): Partial<VisibilityDeps> => ({
  readable: async (who, ids) => ({
    readable: new Set(ids.filter((id) => who.userId === ALICE || id !== RECORD)),
    asked: new Set(ids),
    deleted: new Set(),
    failed: false,
    validUntil: Date.now() + 30_000,
  }),
  labels: async (_org, ids) => new Map(ids.flatMap((id) => (id === String(row._id) ? [[id, row]] : []))),
  audiences: async (_org, ids) => new Map(ids.map((id) => [id, 0])),
  runs: async () => [],
  canUseAgent: async () => true,
  canReadConversation: async () => undefined,
  canReadProject: async () => undefined,
  isServiceAgent: async () => false,
  sharedText: (text) => text,
  switchAt: async () => T1.getTime() - 1,
  labelRule: async () => true,
  store: new VerdictStore(),
})

/** Bob's verdict on the answer, reading `session` as a member through a team. */
const bobSees = async (session: ReaderSession, row: ReaderRow): Promise<string | undefined> => {
  const d = deps(row)
  configureVisibility(d)
  const v = await visibleRows({ userId: BOB, orgId: ORG }, session, [row], { deps: d, member: true, fresh: true })
  return v.get(String(row._id))?.verdict
}

describe('reader check: a share with someone in the chat through a team (finding 8)', () => {
  afterEach(() => resetVisibility())

  const sharedIn = chatWith({ teamId: SALES, addedAt: T1 })
  const shared = answer(teamMembershipOf(sharedIn, [SALES]))

  it('records the team rows they were in through, with when each was added', () => {
    expect(teamMembershipOf(sharedIn, [SALES])).to.equal(`team:${SALES}@${T1.toISOString()}`)
    expect(teamMembershipOf(chatWith({ teamId: OPS, addedAt: T1 }), [SALES])).to.equal(TEAM_MEMBERSHIP)
    expect(teamWaysOf(chatWith({ teamId: SALES, addedAt: T1 }, { teamId: OPS, addedAt: T2 }))).to.deep.equal([
      `${SALES}@${T1.toISOString()}`,
      `${OPS}@${T2.toISOString()}`,
    ])
  })

  it('covers them while that team row is there, other teams added beside it or not', async () => {
    expect(await bobSees(sharedIn, shared)).to.equal('consented')
    expect(await bobSees(chatWith({ teamId: SALES, addedAt: T1 }, { teamId: OPS, addedAt: T3 }), shared)).to.equal('consented')
  })

  it('the team removed and added again, or only another team now: it no longer covers them', async () => {
    expect(await bobSees(chatWith({ teamId: SALES, addedAt: T3 }), shared)).to.equal('hidden')
    expect(await bobSees(chatWith({ teamId: OPS, addedAt: T3 }), shared)).to.equal('hidden')
  })

  it('added by name since: another membership, not covered', async () => {
    const named: ReaderSession = {
      ...sharedIn,
      sharedWith: [...(sharedIn.sharedWith as unknown[]), { userId: BOB, accessLevel: 'read', addedAt: T3 }],
    }
    expect(await bobSees(named, shared)).to.equal('hidden')
  })

  it('a share recorded before (bare `team`) covers them as it did, through any team', async () => {
    const legacy = answer(TEAM_MEMBERSHIP)
    expect(await bobSees(chatWith({ teamId: SALES, addedAt: T3 }), legacy)).to.equal('consented')
  })

  it('a check that says not which team rows the chat has now covers no team member (fail closed)', () => {
    const ver = String(shared.labelVer)
    const viewer = { userId: BOB, orgId: ORG, member: true }
    expect(consentCovers(shared, ver, viewer)).to.equal(false)
    expect(consentCovers(shared, ver, { ...viewer, teamWays: teamWaysOf(sharedIn) })).to.equal(true)
  })
})
