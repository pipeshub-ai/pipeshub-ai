import 'reflect-metadata'
import { expect } from 'chai'
import { createCompareBranch } from '../../../../src/modules/enterprise_search/utils/fork-conversation'

/**
 * Compare copies the caller's chat into a branch of their own. Only an unshared chat can be compared, but one shared
 * before still holds what others wrote while it was: another person's answer to a card goes into the branch as the
 * caller read it, that it was answered, never with what.
 */

const ORG = '6b0c9de2521a64a72eef0001'
const DANA = '6b0c9de2521a64a72eef0002'
const BOB = '6b0c9de2521a64a72eef0003'
const SOURCE = '6b0c9de2521a64a72eef0004'
const WITHHELD = 'Answered a question from the assistant.'

const row = (seq: number, fields: Record<string, unknown>) => ({
  dto: { _id: `6b0c9de2521a64a72eef1${String(seq).padStart(3, '0')}`, sessionId: SOURCE, orgId: ORG, seq, ...fields },
})

const rows = [
  row(1, { messageType: 'user_query', content: 'Which figure leads?', authorUserId: BOB }),
  row(2, { messageType: 'tool_call', content: '', requestedBy: BOB }),
  row(3, { messageType: 'user_query', content: 'User selections:\n1. → CANARY-BOB', authorUserId: BOB, answersCard: 'card' }),
  row(4, { messageType: 'user_query', content: 'Tool approval: allow', authorUserId: BOB }),
  row(5, { messageType: 'user_query', content: 'Tool approval: what does this tool do?', authorUserId: BOB }),
  row(6, { messageType: 'user_query', content: 'User selections:\n1. → CANARY-DANA', authorUserId: DANA }),
  row(7, { messageType: 'user_query', content: 'Tool approval: deny' }),
  row(8, { messageType: 'user_query', content: 'And now?', authorUserId: DANA }),
  // Bob's answer to a card in a turn the harness stored, which names him by `senderId` alone.
  row(9, { messageType: 'user_query', content: 'User selections:\n1. → CANARY-SENDER', senderId: BOB }),
]

function fakeRepo() {
  const appended: Array<Record<string, unknown>> = []
  return {
    appended,
    repo: {
      createSession: async (fields: Record<string, unknown>) => ({ ...fields, _id: '6b0c9de2521a64a72eef9999' }),
      listMessages: async (_id: string, q: { skip: number; limit: number }) => rows.slice(q.skip, q.skip + q.limit),
      appendMessages: async (_id: string, _org: string, batch: Array<Record<string, unknown>>) => void appended.push(...batch),
      discardSession: async () => undefined,
    },
  }
}

describe('a Compare branch of a chat others wrote in while it was shared', () => {
  it("copies Bob's answers to cards only as answered, and Dana's own words whole", async () => {
    const { appended, repo } = fakeRepo()
    const source = { _id: SOURCE, orgId: ORG, userId: DANA, initiator: DANA, title: 't', modelInfo: {} }
    await createCompareBranch(source as never, { _id: 'q', seq: 10 }, DANA, ORG, null, repo as never)
    const contents = appended.map((r) => r.content)
    expect(JSON.stringify(appended)).to.not.include('CANARY-BOB')
    expect(JSON.stringify(appended)).to.not.include('CANARY-SENDER')
    expect(contents).to.deep.equal([
      'Which figure leads?',
      '',
      `User selections:\n${WITHHELD}`,
      `Tool approval:\n${WITHHELD}`,
      // Words of Bob's own that only open like an approval's answer: his question, as everyone read it.
      'Tool approval: what does this tool do?',
      'User selections:\n1. → CANARY-DANA',
      // A row with no author stored is the chat owner's: Dana's.
      'Tool approval: deny',
      'And now?',
      `User selections:\n${WITHHELD}`,
    ])
  })

  it("names Dana as the author of her own questions and answers in the branch, and nobody on Bob's", async () => {
    const { appended, repo } = fakeRepo()
    const source = { _id: SOURCE, orgId: ORG, userId: DANA, initiator: DANA, title: 't', modelInfo: {} }
    await createCompareBranch(source as never, { _id: 'q', seq: 10 }, DANA, ORG, null, repo as never)
    expect(appended.map((r) => r.authorUserId)).to.deep.equal([
      undefined,
      undefined,
      undefined,
      undefined,
      undefined,
      DANA,
      DANA,
      DANA,
      undefined,
    ])
  })
})
