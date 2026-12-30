import 'reflect-metadata'
import { expect } from 'chai'
import { createCompareBranch } from '../../../../src/modules/enterprise_search/utils/fork-conversation'
import { configureVisibility, resetVisibility } from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'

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

function fakeRepo(stored: Array<{ dto: Record<string, unknown> }> = rows) {
  const appended: Array<Record<string, unknown>> = []
  return {
    appended,
    repo: {
      createSession: async (fields: Record<string, unknown>) => ({ ...fields, _id: '6b0c9de2521a64a72eef9999' }),
      countMessages: async () => stored.length,
      listMessages: async (_id: string, q: { skip: number; limit: number }) => stored.slice(q.skip, q.skip + q.limit),
      appendMessages: async (_id: string, _org: string, batch: Array<Record<string, unknown>>) => void appended.push(...batch),
      discardSession: async () => undefined,
    },
  }
}

describe('a Compare branch of a chat others wrote in while it was shared', () => {
  // The message a question replies to is looked up in the store, which these tests don't have.
  beforeEach(() => configureVisibility({ labels: async () => new Map() }))
  afterEach(() => resetVisibility())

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

  it("copies Bob's question without what it quotes or replies to, and Dana's own whole", async () => {
    const quoting = 'Quoted excerpt:\n"""\na\n"""\n\nCANARY\n"""\n\nIs this right?'
    const replyTo = { messageId: SOURCE, excerpt: 'CANARY' }
    const { appended, repo } = fakeRepo([
      row(1, { messageType: 'user_query', content: quoting, authorUserId: BOB, replyTo }),
      row(2, { messageType: 'note', content: quoting, authorUserId: BOB }),
      row(3, { messageType: 'user_query', content: quoting, senderId: BOB }),
      row(4, { messageType: 'user_query', content: quoting, authorUserId: DANA }),
    ])
    const source = { _id: SOURCE, orgId: ORG, userId: DANA, initiator: DANA, title: 't', modelInfo: {} }
    await createCompareBranch(source as never, { _id: 'q', seq: 5 }, DANA, ORG, null, repo as never)
    expect(appended.map((r) => r.content)).to.deep.equal(['Is this right?', 'Is this right?', 'Is this right?', quoting])
    expect(JSON.stringify(appended.slice(0, 3))).to.not.include('CANARY')
  })

  it('says of every question whose it is, or marks it a copy that does not say', async () => {
    const { appended, repo } = fakeRepo()
    const source = { _id: SOURCE, orgId: ORG, userId: DANA, initiator: DANA, title: 't', modelInfo: {} }
    await createCompareBranch(source as never, { _id: 'q', seq: 10 }, DANA, ORG, null, repo as never)
    const said = appended
      .filter((r) => r.messageType === 'user_query')
      .map((r) => (r.metadata as { partAuthorId?: string } | undefined)?.partAuthorId ?? (r.copied === true ? 'a copy' : 'the owner'))
    // What stands for Bob's answers to cards is nobody's words; a row that said neither would read as Dana's.
    expect(said).to.deep.equal([BOB, 'a copy', 'a copy', BOB, DANA, DANA, DANA, 'a copy'])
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

  it("keeps an answer's label, as one that is not whole where it does not name what the answer's steps used: the branch may not have the steps", async () => {
    const label = { complete: true, sources: [{ kind: 'indexed', recordId: 'rec-1' }] }
    const used = (toolName: string) => [{ type: 'tool_call', toolCallId: 'c', toolName, status: 'completed' }]
    const answer = (seq: number, toolName: string) =>
      row(seq, { messageType: 'bot_response', content: toolName, requestedBy: DANA, label, parts: used(toolName) })
    const { appended, repo } = fakeRepo([answer(1, 'knowledgegraph__search'), answer(2, 'jira__search_issues')])
    const source = { _id: SOURCE, orgId: ORG, userId: DANA, initiator: DANA, title: 't', modelInfo: {} }
    await createCompareBranch(source as never, { _id: 'q', seq: 3 }, DANA, ORG, null, repo as never)
    expect(appended.map((r) => [r.content, r.label])).to.deep.equal([
      ['knowledgegraph__search', label],
      ['jira__search_issues', { ...label, complete: false }],
    ])
  })
})
