import { expect } from 'chai'
import mongoose from 'mongoose'
import sinon from 'sinon'
import { MongoConversationRepository } from '../../../src/libs/repositories/conversation/mongo'
import { ChatSession } from '../../../src/modules/enterprise_search/schema/chat.session.schema'
import { ChatSessionMessage } from '../../../src/modules/enterprise_search/schema/chat.session.message.schema'
import Citation from '../../../src/modules/enterprise_search/schema/citation.schema'
import { ChatAnswerClosure } from '../../../src/modules/enterprise_search/schema/chat.answer.closure.schema'
import { CitationVerificationModel } from '../../../src/modules/enterprise_search/schema/citation.verification.schema'
import { asRequestUser } from '../../helpers/request-org-context'

/** Runs `fn` as a request of `orgId` does: the store acts only for the org the call runs as. */
const inOrg = <T>(orgId: unknown, fn: () => T): T => asRequestUser({ orgId: String(orgId) }, fn)

/** Rows a regenerate, an edit or a Compare discard drops take the citations only they named. */

const id = () => new mongoose.Types.ObjectId().toString()
const ORG = id()
const lean = (rows: unknown[]) => ({ lean: async () => rows })
const cites = (...ids: string[]) => ({ citations: ids.map((c) => ({ citationId: new mongoose.Types.ObjectId(c) })) })

describe('Mongo conversation repository: citations of dropped rows', () => {
  afterEach(() => sinon.restore())

  it("a discarded Compare branch takes its own answer's citations, never one another message of the org still names", async () => {
    const [branch, shared, own] = [id(), id(), id()]
    const messageFind = sinon.stub(ChatSessionMessage, 'find')
    messageFind.onFirstCall().returns(lean([cites(shared), cites(own)]) as never)
    messageFind.onSecondCall().returns(lean([cites(shared)]) as never)
    sinon.stub(ChatSessionMessage, 'deleteMany').resolves({ deletedCount: 2 } as never)
    sinon.stub(ChatSession, 'deleteOne').resolves({ deletedCount: 1 } as never)
    sinon.stub(ChatAnswerClosure, 'deleteMany').resolves({ deletedCount: 0 } as never)
    const drop = sinon.stub(Citation, 'deleteMany').resolves({ deletedCount: 1 } as never)
    const rows = sinon.stub(CitationVerificationModel, 'deleteMany').resolves({ deletedCount: 1 } as never)

    await new MongoConversationRepository().discardSession(branch, ORG)

    // any session of the org: the parent, a sibling branch, a fork that shares the ids
    const inUse = messageFind.secondCall.args[0] as unknown as Record<string, unknown>
    expect(inUse).to.not.have.property('sessionId')
    expect(inUse.orgId).to.equal(ORG)
    expect((inUse['citations.citationId'] as { $in: unknown[] }).$in.map(String)).to.have.members([shared, own])
    expect(drop.calledOnce).to.equal(true)
    const filter = drop.firstCall.args[0] as unknown as { _id: { $in: mongoose.Types.ObjectId[] }; 'metadata.orgId': string }
    expect(filter._id.$in.map(String)).to.deep.equal([own])
    expect(filter['metadata.orgId']).to.equal(ORG)
    // CIT-3b: the dropped citation's verification row goes in the same unit, and only its
    expect(rows.firstCall.args[0]).to.deep.equal({ _id: { $in: [`${ORG}:${own}`] }, orgId: ORG })
  })

  it("an erasure's discard removes nothing once the session was restored", async () => {
    sinon.stub(ChatSession, 'exists').returns({ session: async () => null } as never)
    const removeMessages = sinon.stub(ChatSessionMessage, 'deleteMany')
    const removeSession = sinon.stub(ChatSession, 'deleteOne')
    expect(await new MongoConversationRepository().discardSession(id(), ORG, undefined, { onlyDeleted: true }))
      .to.deep.equal({ sessions: 0, messages: 0 })
    expect(removeMessages.called || removeSession.called).to.equal(false)
  })

  it('a deleted session takes no new message: the append finds no live session and stores nothing', async () => {
    const allocate = sinon.stub(ChatSession, 'findOneAndUpdate').resolves(null as never)
    const insert = sinon.stub(ChatSessionMessage, 'insertMany')
    const failed = await new MongoConversationRepository()
      .appendMessages(id(), ORG, [{ messageType: 'user_query', content: 'late' } as never])
      .catch((e: unknown) => e)
    expect((failed as Error).message).to.match(/not found/i)
    expect((allocate.firstCall.args[0] as unknown as Record<string, unknown>).isDeleted).to.deep.equal({ $ne: true })
    expect(insert.called).to.equal(false)
  })

  it('a regenerated answer drops the citations the new answer no longer names', async () => {
    const [session, message, old, kept] = [id(), id(), id(), id()]
    sinon.stub(ChatSessionMessage, 'findOne').resolves({ _id: message, sessionId: session, orgId: ORG, seq: 3, ...cites(old, kept) } as never)
    sinon.stub(ChatSessionMessage, 'findOneAndReplace').resolves({ _id: message, sessionId: session, orgId: ORG, seq: 3, ...cites(kept) } as never)
    // the replacement takes a change stamp from its session first
    sinon.stub(ChatSession, 'findOneAndUpdate').resolves({ rev: 4 } as never)
    sinon.stub(ChatSession, 'find').returns(lean([{ _id: session }]) as never)
    sinon.stub(ChatSessionMessage, 'find').returns(lean([]) as never)
    const drop = sinon.stub(Citation, 'deleteMany').resolves({ deletedCount: 1 } as never)
    const rows = sinon.stub(CitationVerificationModel, 'deleteMany').resolves({ deletedCount: 1 } as never)

    await inOrg(ORG, () => new MongoConversationRepository().replaceMessage(message, ORG, { messageType: 'bot_response', content: 'new', ...cites(kept) } as never))

    expect((drop.firstCall.args[0] as unknown as { _id: { $in: unknown[] } })._id.$in.map(String)).to.deep.equal([old])
    expect(rows.firstCall.args[0]).to.deep.equal({ _id: { $in: [`${ORG}:${old}`] }, orgId: ORG })
  })

  it('rows deleted by an edit take their citations; rows without citations cost no extra delete', async () => {
    const [session, a, b, c] = [id(), id(), id(), id()]
    const messageFind = sinon.stub(ChatSessionMessage, 'find')
    messageFind.onFirstCall().returns(lean([{ sessionId: session, ...cites(c) }]) as never)
    messageFind.onSecondCall().returns(lean([]) as never)
    sinon.stub(ChatSessionMessage, 'deleteMany').resolves({ deletedCount: 2 } as never)
    sinon.stub(ChatSession, 'find').returns(lean([{ _id: session }]) as never)
    const drop = sinon.stub(Citation, 'deleteMany').resolves({ deletedCount: 1 } as never)
    const rows = sinon.stub(CitationVerificationModel, 'deleteMany').resolves({ deletedCount: 1 } as never)

    expect(await new MongoConversationRepository().deleteMessages([a, b], ORG, undefined, session)).to.equal(2)
    expect((drop.firstCall.args[0] as unknown as { _id: { $in: unknown[] } })._id.$in.map(String)).to.deep.equal([c])
    expect(rows.firstCall.args[0]).to.deep.equal({ _id: { $in: [`${ORG}:${c}`] }, orgId: ORG })

    drop.resetHistory()
    messageFind.reset()
    messageFind.returns(lean([]) as never)
    await new MongoConversationRepository().deleteMessages([a], ORG, undefined, session)
    expect(drop.called).to.equal(false)
    expect(rows.callCount).to.equal(1)
  })
})
