import { expect } from 'chai'
import mongoose from 'mongoose'
import sinon from 'sinon'
import { HANDED_OVER } from '../../../src/libs/repositories/conversation/chat-files'
import { MongoConversationRepository } from '../../../src/libs/repositories/conversation/mongo'
import { ChatSession } from '../../../src/modules/enterprise_search/schema/chat.session.schema'
import { asRequestUser } from '../../helpers/request-org-context'

/** The summary of a chat that was handed over tells why its newest run failed, when that run was its owner's. */

const id = () => new mongoose.Types.ObjectId().toString()
const [ORG, BOB, ANN] = [id(), id(), id()]

/** `row` as a read that selects `fields` returns it: the fields named, and of a sliced list its newest entry. */
const selected = (row: Record<string, unknown>, fields: Record<string, 1 | { $slice: number }>) =>
  Object.fromEntries(
    Object.entries(row)
      .filter(([key]) => key === '_id' || key in fields)
      .map(([key, value]) => [key, typeof fields[key] === 'object' ? (value as unknown[]).slice(fields[key].$slice) : value]),
  )

const handedOver = (requestedBy: string) => ({
  _id: id(),
  orgId: ORG,
  userId: ANN,
  initiator: ANN,
  title: 'chat',
  status: 'Failed',
  failReason: 'the newest reason',
  conversationErrors: [
    { message: 'an earlier reason', requestedBy: ANN },
    { message: 'the newest reason', requestedBy },
  ],
  metadata: { [HANDED_OVER]: [{ from: BOB, at: 1 }] },
})

describe('Mongo conversation repository: the summary of a chat that was handed over', () => {
  afterEach(() => sinon.restore())

  const reads = {
    findVisibleSummary: async (row: Record<string, unknown>) => {
      sinon.stub(ChatSession, 'findOne').returns({
        select: (fields: never) => ({ lean: () => ({ exec: async () => selected(row, fields) }) }),
      } as never)
      return asRequestUser({ orgId: ORG }, () =>
        new MongoConversationRepository().findVisibleSummary({ scope: { kind: 'chat' }, orgId: ORG, userId: ANN, owned: true, shared: false, id: String(row._id) } as never))
    },
    listForksOf: async (row: Record<string, unknown>) => {
      sinon.stub(ChatSession, 'find').returns({
        select: (fields: never) => ({ sort: () => ({ limit: async () => [selected(row, fields)] }) }),
      } as never)
      const [fork] = await asRequestUser({ orgId: ORG }, () =>
        new MongoConversationRepository().listForksOf({ kind: 'chat' }, id(), { orgId: ORG, userId: ANN }))
      return fork
    },
  }

  for (const [name, read] of Object.entries(reads)) {
    it(`${name}: its owner's own failure is told, without the error it was judged by`, async () => {
      const summary = await read(handedOver(ANN))
      expect(summary).to.include({ failReason: 'the newest reason' })
      expect(summary).to.not.have.property('conversationErrors')
    })

    it(`${name}: a failure of whoever had the chat before is not`, async () => {
      const summary = await read(handedOver(BOB))
      expect(summary).to.include({ title: 'chat', status: 'Failed' })
      expect(JSON.stringify(summary)).to.not.include('reason')
    })
  }
})
