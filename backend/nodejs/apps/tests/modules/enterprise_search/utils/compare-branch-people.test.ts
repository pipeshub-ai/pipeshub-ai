import 'reflect-metadata'
import { expect } from 'chai'
import { createCompareBranch } from '../../../../src/modules/enterprise_search/utils/fork-conversation'
import { configureVisibility, resetVisibility } from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'

/**
 * A Compare branch is the caller's own chat. A question another person asked while it was shared goes into it
 * without the people that person filtered by, and names only the sources the caller can open, as the page shows them.
 */

const ORG = '6b0c9de2521a64a72eef0001'
const DANA = '6b0c9de2521a64a72eef0002'
const BOB = '6b0c9de2521a64a72eef0003'
const SOURCE = '6b0c9de2521a64a72eef0004'
const PEOPLE = [{ roles: ['author'], ids: ['person-1'], labels: ['Priya Shah'] }]
const APPS = [{ id: 'app-1', name: 'Drive', nodeType: 'app', connector: 'DRIVE' }]

const row = (seq: number, fields: Record<string, unknown>) => ({
  dto: { _id: `6b0c9de2521a64a72eef1${String(seq).padStart(3, '0')}`, sessionId: SOURCE, orgId: ORG, seq, ...fields },
})
const rows = [
  row(1, { messageType: 'user_query', content: "Bob's", authorUserId: BOB, appliedFilters: { people: PEOPLE, apps: APPS } }),
  // The owner's own question stores no author.
  row(2, { messageType: 'user_query', content: "Dana's", appliedFilters: { people: PEOPLE, apps: APPS } }),
]

describe('a Compare branch copies only the caller own people filter', () => {
  afterEach(() => resetVisibility())

  /** The rows of the branch when Dana can open `opens`; null: when that can't be checked. */
  const branchOf = async (opens: string[] | null) => {
    configureVisibility({
      readable: async (_who, ids) => ({ readable: new Set(opens ?? []), asked: new Set(opens === null ? [] : ids), deleted: new Set<string>(), failed: opens === null, validUntil: Date.now() + 30_000 }),
    })
    const appended: Array<Record<string, any>> = []
    const repo = {
      createSession: async (fields: Record<string, unknown>) => ({ ...fields, _id: '6b0c9de2521a64a72eef9999' }),
      countMessages: async () => rows.length,
      listMessages: async (_id: string, q: { skip: number; limit: number }) => rows.slice(q.skip, q.skip + q.limit),
      appendMessages: async (_id: string, _org: string, batch: Array<Record<string, any>>) => void appended.push(...batch),
      discardSession: async () => undefined,
    }
    const source = { _id: SOURCE, orgId: ORG, userId: DANA, initiator: DANA, title: 't', modelInfo: {} }
    await createCompareBranch(source as never, { _id: 'q', seq: 9 }, DANA, ORG, null, repo as never)
    return { bobs: appended[0]!, danas: appended[1]! }
  }

  it("drops Bob's people, keeps the place chips, and keeps Dana's own", async () => {
    const { bobs, danas } = await branchOf(['app-1'])
    expect(bobs.appliedFilters).to.not.have.property('people')
    expect(JSON.stringify(bobs)).to.not.include('Priya Shah')
    expect(bobs.appliedFilters.apps).to.deep.equal(APPS)
    expect(danas.appliedFilters.people).to.deep.equal(PEOPLE)
  })

  // Bob's question names him by its author alone, which no copy keeps.
  for (const [when, opens] of [["Dana can't open", []], ['whose access could not be checked', null]] as const) {
    it(`a source of Bob's question ${when} has neither name nor id; Dana's own stay`, async () => {
      const { bobs, danas } = await branchOf(opens as string[] | null)
      expect(bobs.content).to.equal("Bob's")
      expect(bobs.appliedFilters.apps).to.have.length(1)
      expect(bobs.appliedFilters.apps[0]).to.include({ redacted: true, name: 'Restricted source' })
      expect(JSON.stringify(bobs)).to.not.include('app-1').and.not.include('Drive')
      expect(danas.appliedFilters.apps).to.deep.equal(APPS)
    })
  }
})
