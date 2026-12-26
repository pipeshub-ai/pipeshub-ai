/**
 * Who hears of a project chat's change, on a MongoDB replica set: the share route behind its real guard, the real
 * sharing write, the real move route, and the read rule on the chat as stored after the change. A share row that the
 * read rule does not count (an agent chat its owner archived) gives no access, so its person gets neither the sidebar
 * event nor the "shared a chat with you" notice; the share itself still saves. Moving a chat into or out of a project
 * tells its owner and the people it is shared with who can read it, of each project it left or joined.
 *
 * Needs MONGO_IT_URI (a replica set), as `npm run test:itest` runs it.
 */
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import mongoose, { Types } from 'mongoose'
import { randomUUID } from 'crypto'
import { ChatSession } from '../../../src/modules/enterprise_search/schema/chat.session.schema'
import { Users } from '../../../src/modules/user_management/schema/users.schema'
import { Notifications } from '../../../src/modules/notification/schema/notification.schema'
import { ConversationSharing } from '../../../src/modules/enterprise_search/services/conversation/sharing/conversation-sharing'
import { conversationExtensions } from '../../../src/modules/enterprise_search/services/conversation/conversation-extensions'
import { NotificationContainer } from '../../../src/modules/notification/container/notification.container'
import * as controller from '../../../src/modules/enterprise_search/controller/es_controller'
import {
  CHAT_SECTION_CHANGED_EVENT,
  useChatReaders,
} from '../../../src/modules/enterprise_search/utils/chat-section-change'
import { ProjectsFeature } from '../../../src/modules/projects/utils/projects-feature'
import { ProjectService } from '../../../src/modules/projects/services/project.service'
import type { ProjectAccess } from '../../../src/modules/projects/types/project.interfaces'
import { behindGuard, realGuards } from './helpers/guarded-chat'
import { asRequestUser } from '../../helpers/request-org-context'

const URI = process.env.MONGO_IT_URI
const describeIfMongo = URI ? describe : describe.skip

describeIfMongo('who hears of a project chat change, on a MongoDB replica set', function () {
  this.timeout(60_000)
  const ORG = new Types.ObjectId()
  const P = new Types.ObjectId()
  const Q = new Types.ObjectId()
  const AGENT = 'agent-1'
  const owner = new Types.ObjectId()
  const ann = new Types.ObjectId()
  const bob = new Types.ObjectId()
  const carol = new Types.ObjectId()
  let told: Array<{ room: string; data: unknown }>
  /** Each read check: the people asked about. */
  let checks: Array<readonly string[]>

  before(async () => {
    await mongoose.connect(URI as string, { dbName: `section_audience_${randomUUID().slice(0, 8)}` })
    await Promise.all([ChatSession.init(), Notifications.init()])
    await Users.collection.insertMany(
      [owner, ann, bob, carol].map((_id, i) => ({ _id, orgId: ORG, email: `p${i}@audience.test`, slug: `p${i}-${String(_id)}`, fullName: `Person ${i}`, isDeleted: false })),
    )
  })
  after(async () => {
    await mongoose.connection.db?.dropDatabase().catch(() => undefined)
    await mongoose.disconnect()
  })
  beforeEach(() => {
    told = []
    checks = []
    sinon.stub(NotificationContainer, 'getNotificationService').returns({
      emitToRoom: (room: string, event: string, data: unknown) => {
        if (event === CHAT_SECTION_CHANGED_EVENT) told.push({ room, data })
        return true
      },
      sendToUser: () => true,
    } as never)
    // The default policy's guards, counted: what the share and move routes ask once per change.
    useChatReaders(async (chat, userIds) => {
      checks.push(userIds)
      return realGuards().readersAmong(chat, userIds)
    })
    const content = conversationExtensions().content
    sinon.stub(content, 'shared').resolves()
    sinon.stub(content, 'revoke').resolves()
    sinon.stub(content, 'unshared').resolves()
    sinon.stub(ProjectsFeature, 'isEnabled').resolves(true)
    sinon.stub(ProjectService, 'touchActivity').resolves()
    sinon.stub(ProjectService, 'assertAccess').callsFake(async (_org, _user, projectId) => ({
      role: 'owner',
      project: { _id: new Types.ObjectId(projectId) } as unknown as ProjectAccess['project'],
    }) as ProjectAccess)
  })
  afterEach(() => {
    useChatReaders(undefined)
    sinon.restore()
  })

  const seed = async (extra: Record<string, unknown> = {}) =>
    String((await ChatSession.create({ orgId: ORG, userId: owner, initiator: owner, title: 'Secret launch codename', projectId: P, projectVisibility: 'private', ...extra }))._id)
  const row = (id: Types.ObjectId) => ({ userId: id, accessLevel: 'read' })
  const rooms = (projectId = P) =>
    told.filter((t) => (t.data as { projectId: string }).projectId === String(projectId)).map((t) => t.room).sort()
  const noticesFor = async (sid: string) =>
    (await Notifications.find({ orgId: ORG }).lean())
      .filter((n) => JSON.stringify(n).includes(sid))
      .map((n) => String((n as { assignedTo?: unknown }).assignedTo))
      .sort()

  /** A route behind its real guard, as the owner's request. */
  const route = async (handler: unknown, op: 'manageSharing' | 'linkProject', kind: 'chat' | 'agent', params: Record<string, string>, body: Record<string, unknown>) => {
    let status = 0
    let failure: unknown
    const res = { status: (s: number) => ((status = s), res), json: () => res }
    const req = { user: { userId: String(owner), orgId: String(ORG) }, params, body, headers: {}, query: {}, context: { requestId: 'audience' } }
    await asRequestUser({ userId: String(owner), orgId: String(ORG) }, () =>
      behindGuard(realGuards(), op, handler as never, kind)(req as never, res as never, ((e?: unknown) => (failure = e)) as never),
    )
    return { status, failure }
  }
  const share = (sid: string, userIds: Types.ObjectId[], agentKey?: string) =>
    route(
      agentKey ? controller.shareAgentConversation({} as never, new ConversationSharing({} as never, true)) : controller.shareConversationById({} as never, new ConversationSharing({} as never, true)),
      'manageSharing',
      agentKey ? 'agent' : 'chat',
      { conversationId: sid, ...(agentKey && { agentKey }) },
      { userIds: userIds.map(String) },
    )
  const moveTo = (sid: string, projectId: Types.ObjectId | null) =>
    route(
      (req: never, res: never, next: never) => controller.setConversationProject(req, res, next),
      'linkProject',
      'chat',
      { conversationId: sid },
      { projectId: projectId === null ? null : String(projectId) },
    )

  it('an archived agent chat in a project: the share saves, but Ann, whom the read rule refuses, gets no event and no notice', async () => {
    const sid = await seed({ sessionType: 'agent', agentKey: AGENT, isArchived: true })
    const out = await share(sid, [ann], AGENT)

    expect(out.failure, String(out.failure)).to.equal(undefined)
    expect(out.status).to.equal(200)
    const stored = (await ChatSession.findById(sid).lean())!
    expect((stored.sharedWith ?? []).map((r) => String(r.userId))).to.deep.equal([String(ann)])
    expect(rooms()).to.deep.equal([String(owner)])
    expect(await noticesFor(sid)).to.deep.equal([])
  })

  it('the same agent chat not archived: Ann is told and gets her notice', async () => {
    const sid = await seed({ sessionType: 'agent', agentKey: AGENT })
    expect((await share(sid, [ann], AGENT)).status).to.equal(200)
    expect(rooms()).to.deep.equal([String(ann), String(owner)].sort())
    expect(await noticesFor(sid)).to.deep.equal([String(ann)])
  })

  it('one read check for everyone a share reached, never for someone already in it, and payloads of ids only', async () => {
    const sid = await seed({ isShared: true, sharedWith: [row(bob)] })
    const findLive = sinon.spy(ChatSession, 'findOne')
    expect((await share(sid, [ann, bob, carol])).status).to.equal(200)
    expect(checks).to.deep.equal([[String(owner), String(ann), String(carol)]])
    expect(rooms()).to.deep.equal([String(owner), String(ann), String(carol)].sort())
    for (const t of told) expect(t.data).to.deep.equal({ conversationId: sid, projectId: String(P) })
    expect(JSON.stringify(told)).to.not.include('Secret')
    expect(await noticesFor(sid)).to.deep.equal([String(ann), String(carol)].sort())
    // The guard's read, the write's read, and one read for the check.
    expect(findLive.callCount).to.be.at.most(4)
  })

  it('into a project: the owner and the people who can read it are told of that project; a row the rule does not count is not', async () => {
    // Bob's row is stored, but the chat is not marked shared, so the rule gives him no access.
    const sid = await seed({ projectId: undefined, projectVisibility: undefined, isShared: false, sharedWith: [row(bob)] })
    await ChatSession.updateOne({ _id: sid }, { $unset: { projectId: 1, projectVisibility: 1 } })
    const shared = await seed({ projectId: undefined, projectVisibility: undefined, isShared: true, sharedWith: [row(ann)] })
    await ChatSession.updateOne({ _id: shared }, { $unset: { projectId: 1, projectVisibility: 1 } })

    expect((await moveTo(sid, P)).status).to.equal(200)
    expect(rooms()).to.deep.equal([String(owner)])
    told = []
    expect((await moveTo(shared, P)).status).to.equal(200)
    expect(rooms()).to.deep.equal([String(ann), String(owner)].sort())
    expect(checks).to.deep.equal([[String(owner), String(bob)], [String(owner), String(ann)]])
  })

  it('out of a project, and from one to another: each project it left or joined', async () => {
    const sid = await seed({ isShared: true, sharedWith: [row(ann)] })
    expect((await moveTo(sid, Q)).status).to.equal(200)
    expect(rooms(P)).to.deep.equal([String(ann), String(owner)].sort())
    expect(rooms(Q)).to.deep.equal([String(ann), String(owner)].sort())
    told = []
    expect((await moveTo(sid, null)).status).to.equal(200)
    expect(rooms(Q)).to.deep.equal([String(ann), String(owner)].sort())
    expect(told).to.have.length(2)
    expect(checks).to.have.length(2)
  })
})
