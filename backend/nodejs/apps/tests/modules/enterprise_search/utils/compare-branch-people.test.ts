import 'reflect-metadata'
import { expect } from 'chai'
import { createCompareBranch } from '../../../../src/modules/enterprise_search/utils/fork-conversation'

/**
 * A Compare branch is the caller's own chat. A question another person asked while it was shared goes into it
 * without the people that person filtered by: a copy that kept them would read as the caller's own filter.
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
  it("drops Bob's people, keeps the place chips, and keeps Dana's own", async () => {
    const appended: Array<Record<string, any>> = []
    const [bobs, danas] = [0, 1]
    const repo = {
      createSession: async (fields: Record<string, unknown>) => ({ ...fields, _id: '6b0c9de2521a64a72eef9999' }),
      listMessages: async (_id: string, q: { skip: number; limit: number }) => rows.slice(q.skip, q.skip + q.limit),
      appendMessages: async (_id: string, _org: string, batch: Array<Record<string, any>>) => void appended.push(...batch),
      discardSession: async () => undefined,
    }
    const source = { _id: SOURCE, orgId: ORG, userId: DANA, initiator: DANA, title: 't', modelInfo: {} }
    await createCompareBranch(source as never, { _id: 'q', seq: 9 }, DANA, ORG, null, repo as never)
    expect(appended[bobs]!.appliedFilters).to.not.have.property('people')
    expect(JSON.stringify(appended[bobs]!)).to.not.include('Priya Shah')
    expect(appended[bobs]!.appliedFilters.apps).to.deep.equal(APPS)
    expect(appended[danas]!.appliedFilters.people).to.deep.equal(PEOPLE)
  })
})
