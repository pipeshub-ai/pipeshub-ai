import { expect } from 'chai'
import { Types } from 'mongoose'
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema'
import { validationErrorOf } from '../../../helpers/validation-error'

describe('enterprise_search/schema/chat.session.schema: isPinned', () => {
  const newSession = (fields: Record<string, unknown> = {}) =>
    new ChatSession({
      userId: new Types.ObjectId(),
      orgId: new Types.ObjectId(),
      initiator: new Types.ObjectId(),
      title: 'a chat',
      ...fields,
    })

  it('is an optional boolean', () => {
    const path = ChatSession.schema.path('isPinned')

    expect(path).to.exist
    expect(path.instance).to.equal('Boolean')
    expect(path.isRequired).to.not.equal(true)
  })

  // A stored `false` would sort ahead of chats that have no field at all in a
  // descending sort, and scramble the recency order of every unpinned chat.
  it('has no default, so a new or older chat is missing the field rather than false', async () => {
    expect(ChatSession.schema.path('isPinned').options.default).to.equal(undefined)
    expect(newSession().toObject()).to.not.have.property('isPinned')
    expect(await validationErrorOf(newSession())).to.equal(undefined)
  })

  it('keeps a pin when one is set', async () => {
    const session = newSession({ isPinned: true })

    expect(session.isPinned).to.equal(true)
    expect(session.toObject().isPinned).to.equal(true)
    expect(await validationErrorOf(session)).to.equal(undefined)
  })
})

// The reader check reads it, so it is declared where every build has it: an undeclared field never reaches the store.
describe('enterprise_search/schema/chat.session.schema: projectVisibleAt', () => {
  const newSession = (fields: Record<string, unknown> = {}) =>
    new ChatSession({
      userId: new Types.ObjectId(),
      orgId: new Types.ObjectId(),
      initiator: new Types.ObjectId(),
      title: 'a chat',
      ...fields,
    })

  it('is an optional date with no default', () => {
    const path = ChatSession.schema.path('projectVisibleAt')

    expect(path).to.exist
    expect(path.instance).to.equal('Date')
    expect(path.isRequired).to.not.equal(true)
    expect(path.options.default).to.equal(undefined)
    expect(newSession().toObject()).to.not.have.property('projectVisibleAt')
  })

  it('keeps the time it is set to', async () => {
    const at = new Date('2026-03-04T05:06:07.000Z')
    const session = newSession({ projectVisibleAt: at })

    expect(session.toObject().projectVisibleAt).to.deep.equal(at)
    expect(await validationErrorOf(session)).to.equal(undefined)
  })
})

describe('enterprise_search/schema/chat.session.schema: agent chats in projects', () => {
  it('declares the partial index of live agent chats in a project, by id, which the start-up move-out pages', () => {
    const idx = (ChatSession.schema.indexes() as Array<[Record<string, number>, Record<string, unknown> | undefined]>).find(
      ([, opts]) => opts?.name === 'agent_chats_in_projects',
    )
    expect(idx?.[0]).to.deep.equal({ sessionType: 1, _id: 1 })
    expect(idx?.[1]?.partialFilterExpression).to.deep.equal({
      sessionType: 'agent',
      projectId: { $type: 'objectId' },
      isDeleted: false,
    })
  })
})

describe('enterprise_search/schema/chat.session.schema: a project list section', () => {
  it("declares one person's chats in one project, newest first, which the Your chats section reads", () => {
    const keys = (ChatSession.schema.indexes() as Array<[Record<string, number>, unknown]>).map(([key]) => key)
    expect(keys).to.deep.include({ userId: 1, projectId: 1, orgId: 1, isDeleted: 1, lastActivityAt: -1, _id: -1 })
  })
})

describe('enterprise_search/schema/chat.session.schema: the shared section of a project list', () => {
  it('declares the chats others may read, by project, newest first: shared, readable by the project, or with share rows', () => {
    const shared = (ChatSession.schema.indexes() as Array<[Record<string, number>, Record<string, unknown>]>).filter(
      ([, options]) => options?.name === 'project_shared_chats',
    )
    expect(shared).to.have.length(1)
    expect(shared[0]![0]).to.deep.equal({ orgId: 1, projectId: 1, isDeleted: 1, lastActivityAt: -1, _id: -1 })
    expect(shared[0]![1].partialFilterExpression).to.deep.equal({
      $or: [{ isShared: true }, { projectVisibility: 'project' }, { 'sharedWith.0': { $type: 'object' } }],
    })
  })
})
