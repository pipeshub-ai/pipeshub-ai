/**
 * The move-out of agent chats from projects against a real MongoDB replica set: what it moves, what it leaves, and that
 * a second run writes nothing.
 *
 *   MONGO_IT_URI='mongodb://localhost:27017/itest?replicaSet=rs0&directConnection=true' REDIS_IT_URL=… npm run test:itest
 */
import 'reflect-metadata'
import { expect } from 'chai'
import mongoose, { Types } from 'mongoose'
import { ChatSession } from '../../../../../src/modules/enterprise_search/schema/chat.session.schema'
import { MongoConversationRepository } from '../../../../../src/libs/repositories/conversation/mongo'
import { AgentChatsOutOfProjectsMigration } from '../../../../../src/modules/configuration_manager/services/migrations/agent_chats_out_of_projects.migration'
import { useConversationExtensions } from '../../../../../src/modules/enterprise_search/services/conversation/conversation-extensions'
import { connectHarnessMongo, disconnectHarnessMongo, registerHarnessModels } from '../../../agent-harness/support/harness-mongo'
import { createMockLogger } from '../../../../helpers/mock-logger'

registerHarnessModels([ChatSession] as unknown as Array<mongoose.Model<never>>)

const describeIfMongo = process.env.MONGO_IT_URI ? describe : describe.skip
const oid = () => new Types.ObjectId()
/** An access policy that keeps an access version, so the move must move it as an unlink does. */
const versionedAcl = {
  versionBump: () => ({ $inc: { __v: 1 } }),
  bumpDocument: () => undefined,
  projectPlacement: () => ({ set: {}, unset: [] as string[] }),
}

describeIfMongo('agent chats out of projects (MongoDB)', function () {
  this.timeout(120_000)
  before(connectHarnessMongo)
  after(disconnectHarnessMongo)
  beforeEach(() => useConversationExtensions({ acl: versionedAcl } as never))
  afterEach(() => useConversationExtensions(undefined))

  const seed = async (fields: Record<string, unknown>): Promise<Types.ObjectId> => {
    const _id = oid()
    await ChatSession.collection.insertOne({
      _id,
      userId: oid(),
      initiator: oid(),
      title: 'chat',
      sessionType: 'chat',
      isDeleted: false,
      isArchived: false,
      rev: 0,
      __v: 0,
      lastActivityAt: Date.now(),
      ...fields,
    })
    return _id
  }
  const raw = async (id: Types.ObjectId) => ChatSession.collection.findOne({ _id: id })

  it('moves every live agent chat out of its project once, and a second run changes nothing', async () => {
    const orgA = oid(), orgB = oid(), project = oid(), reader = oid()
    const agent = { sessionType: 'agent', agentKey: 'agent-1' }
    const privateOne = await seed({ ...agent, orgId: orgA, projectId: project, projectVisibility: 'private' })
    const readable = await seed({ ...agent, orgId: orgB, projectId: project, projectVisibility: 'project', isArchived: true })
    const named = await seed({
      ...agent,
      orgId: orgA,
      projectId: project,
      projectVisibility: 'project',
      isShared: true,
      sharedWith: [{ _id: oid(), userId: reader, accessLevel: 'read' }],
    })
    const plain = await seed({ orgId: orgA, projectId: project, projectVisibility: 'project' })
    const outside = await seed({ ...agent, orgId: orgA })
    const deleted = await seed({ ...agent, orgId: orgA, projectId: project, isDeleted: true })
    const moving = [privateOne, readable, named]
    // The world: three live agent chats in the project, and three chats the move must leave.
    for (const id of moving) expect((await raw(id))?.projectId).to.deep.equal(project)

    const first = await new AgentChatsOutOfProjectsMigration(createMockLogger() as never, new MongoConversationRepository()).run()

    expect(first).to.deep.equal({ found: 3, projectReadable: 2, withMembers: 1, moved: 3, skipped: 0, errored: 0 })
    for (const id of moving) {
      const doc = (await raw(id))!
      expect(doc, String(id)).to.not.have.property('projectId')
      expect(doc).to.not.have.property('projectVisibility')
      expect(doc).to.include({ rev: 1, __v: 1, sessionType: 'agent', agentKey: 'agent-1', isDeleted: false })
    }
    expect((await raw(named))!.sharedWith).to.have.length(1)
    expect((await raw(readable))!.isArchived).to.equal(true)
    expect(await raw(plain)).to.deep.include({ projectId: project, projectVisibility: 'project', rev: 0 })
    expect(await raw(outside)).to.not.have.property('projectId')
    expect(await raw(deleted)).to.deep.include({ projectId: project, rev: 0 })

    const everything = await ChatSession.collection.find({}).sort({ _id: 1 }).toArray()
    const second = await new AgentChatsOutOfProjectsMigration(createMockLogger() as never, new MongoConversationRepository()).run()

    expect(second).to.deep.equal({ found: 0, projectReadable: 0, withMembers: 0, moved: 0, skipped: 0, errored: 0 })
    expect(await ChatSession.collection.find({}).sort({ _id: 1 }).toArray()).to.deep.equal(everything)
  })

  /** What MongoDB did for each page read of the move-out while `fn` ran (the profiler's record of each `find`). */
  const pageReads = async (fn: () => Promise<unknown>) => {
    const db = mongoose.connection.db!
    await db.command({ profile: 2 })
    try {
      await fn()
    } finally {
      await db.command({ profile: 0 })
    }
    const ops = await db
      .collection('system.profile')
      .find({ ns: `${db.databaseName}.chatSessions`, 'command.find': 'chatSessions', 'command.filter.sessionType': 'agent', 'command.filter.projectId': { $exists: true } })
      .toArray()
    await db.collection('system.profile').drop()
    return ops.map((op) => ({ keys: op.keysExamined as number, docs: op.docsExamined as number, plan: String(op.planSummary), rows: op.nreturned as number }))
  }

  it('reads only the live agent chats in a project, through their own index, however many other chats there are', async () => {
    const org = oid(), project = oid()
    const many = (n: number, fields: Record<string, unknown>) =>
      Array.from({ length: n }, () => ({ _id: oid(), orgId: org, userId: oid(), initiator: oid(), title: 'chat', isDeleted: false, isArchived: false, lastActivityAt: Date.now(), sessionType: 'chat', ...fields }))
    // Chats the move-out must not read: plain chats in a project, agent chats in none, deleted agent chats in a project.
    await ChatSession.collection.insertMany([
      ...many(1500, { projectId: project, projectVisibility: 'project' }),
      ...many(1500, { sessionType: 'agent', agentKey: 'agent-1' }),
      ...many(300, { sessionType: 'agent', agentKey: 'agent-1', projectId: project, isDeleted: true }),
    ])
    const left = [
      await seed({ sessionType: 'agent', agentKey: 'agent-1', orgId: org, projectId: project }),
      await seed({ sessionType: 'agent', agentKey: 'agent-1', orgId: org, projectId: oid(), projectVisibility: 'project' }),
    ]
    const repo = new MongoConversationRepository()
    const inProjects = await ChatSession.collection.countDocuments({ sessionType: 'agent', projectId: { $type: 'objectId' }, isDeleted: false })
    // The world: these two are the only live agent chats in a project, among thousands of chats in projects or of agents.
    expect(inProjects).to.equal(2)

    const [withTwo] = await pageReads(() => repo.listAgentSessionsInProjects(null, 200))
    expect(withTwo?.rows).to.equal(2)
    // The partial index of live agent chats in a project (`agent_chats_in_projects`), the only one on these keys.
    expect(withTwo?.plan).to.equal('IXSCAN { sessionType: 1, _id: 1 }')
    expect(withTwo!.keys, 'index keys read').to.be.at.most(inProjects + 1)
    expect(withTwo!.docs, 'documents read').to.be.at.most(inProjects)

    expect(await new AgentChatsOutOfProjectsMigration(createMockLogger() as never, repo).run()).to.include({ found: 2, moved: 2 })
    for (const id of left) expect(await raw(id)).to.not.have.property('projectId')

    // Nothing left to move: a start reads one index key and no document.
    const [none] = await pageReads(() => repo.listAgentSessionsInProjects(null, 200))
    expect(none).to.deep.include({ rows: 0, docs: 0 })
    expect(none!.keys).to.be.at.most(1)
    expect(none!.plan).to.equal('IXSCAN { sessionType: 1, _id: 1 }')
  })
})
