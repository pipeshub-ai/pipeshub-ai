import { expect } from 'chai'
import sinon from 'sinon'
import { HarnessConversationReader } from '../../../src/libs/repositories/agent-harness/conversation-reader/mongo'
import { finishedTurn } from '../../../src/libs/repositories/agent-harness/conversation-reader/turn'
import { ChatSession } from '../../../src/modules/enterprise_search/schema/chat.session.schema'
import * as searchUtils from '../../../src/modules/enterprise_search/utils/utils'

/**
 * A durable run's `RUN_FINISHED` carries the turn its answer ended, as the legacy stream's `frame=turn`: the question,
 * the run's own rows and the answer, oldest first. Never the chat's earlier rows, which the page already has, or may not
 * read at all (NHB-1).
 */

const SESSION = { _id: 's1', orgId: 'o1', userId: 'u1', initiator: 'u1', title: 'chat' }

/** The chat's latest rows, newest first, as the readers list them. */
const newest = [
  { _id: 'a2', messageType: 'bot_response', content: 'answer 2', runId: 'run-2', inReplyTo: 'q2' },
  { _id: 'n1', messageType: 'note', content: 'a note from someone else' },
  { _id: 'c2', messageType: 'tool_call', content: 'card', runId: 'run-2' },
  { _id: 'q2', messageType: 'user_query', content: 'question 2' },
  { _id: 'a1', messageType: 'bot_response', content: 'EARLIER answer', runId: 'run-1', inReplyTo: 'q1' },
  { _id: 'q1', messageType: 'user_query', content: 'EARLIER question' },
]

describe("finishedTurn: a harness run's end carries the turn that ended", () => {
  it("is the turn's question, the run's card and its answer, oldest first, marked a turn frame", async () => {
    const out = await finishedTurn(SESSION, newest)

    expect(out.frame).to.equal('turn')
    expect((out.messages as Array<{ _id: string }>).map((m) => m._id)).to.deep.equal(['q2', 'c2', 'a2'])
    expect(JSON.stringify(out)).to.not.include('EARLIER')
  })

  it('an answer that names no question carries the newest question before it', async () => {
    const out = await finishedTurn(SESSION, [{ ...newest[0], inReplyTo: undefined }, ...newest.slice(1)])

    expect((out.messages as Array<{ _id: string }>).map((m) => m._id)).to.deep.equal(['q2', 'c2', 'a2'])
  })

  it("keeps the session's owner, members and whether its title was typed, which the watcher's title is judged by", async () => {
    const sharedWith = [{ userId: 'u2', readsFrom: '2026-12-12T22:15:10Z' }]
    const out = await finishedTurn({ ...SESSION, sharedWith, titleNamed: false }, newest)

    expect(out).to.include({ userId: 'u1', titleNamed: false })
    expect(out.sharedWith).to.deep.equal(sharedWith)
  })

  it('a run with no answer among the rows carries none', async () => {
    const out = await finishedTurn(SESSION, [{ _id: 'q1', messageType: 'user_query', content: 'EARLIER question' }])

    expect(out.messages).to.deep.equal([])
    expect(out.frame).to.equal('turn')
  })
})

describe('the MongoDB reader of a finished run', () => {
  afterEach(() => sinon.restore())

  it("leaves out whose chat it was before a hand-over, and keeps the chat's other metadata", async () => {
    const metadata = { note: 'kept', handedOver: [{ from: 'earlier-owner', seq: 1 }] }
    const session = new ChatSession({ orgId: '507f191e810c19729de860e1', userId: '507f191e810c19729de860e2', initiator: '507f191e810c19729de860e2', title: 'chat', metadata })
    sinon.stub(ChatSession, 'findOne').resolves(session)
    sinon.stub(searchUtils, 'getMessages').resolves([])

    const out = await new HarnessConversationReader().finishedConversation({ orgId: String(session.orgId), sessionId: String(session._id), actorId: 'u1' })

    // Read as the map it is: JSON would write it as `{}`, whatever it holds.
    const read = out?.metadata as Map<string, unknown>
    expect([...read.entries()]).to.deep.equal([['note', 'kept']])
  })
})
