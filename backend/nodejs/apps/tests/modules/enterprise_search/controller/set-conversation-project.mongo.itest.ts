/**
 * Moving a chat into, between and out of projects on a MongoDB replica set: the move keeps who can read the chat. The
 * chat is moved through the real route handler behind the real default guard, the store keeps the visibility the move
 * chose, and a member of the target project then reads the chat through the same guard only when it was visible to its
 * project before the move, and that project is still a live project of the org. Projects are real documents read through
 * the project repository. Runs with the default access policy (the plain project-link write) and with one that keeps
 * access versions (the access policy's write). Needs MONGO_IT_URI (rs0); `test:itest` exits without it.
 */
import 'reflect-metadata'
import { expect } from 'chai'
import mongoose from 'mongoose'
import sinon from 'sinon'
import { setConversationProject } from '../../../../src/modules/enterprise_search/controller/es_controller'
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema'
import { Project } from '../../../../src/modules/projects/schema/project.schema'
import { ProjectService } from '../../../../src/modules/projects/services/project.service'
import { ProjectsFeature } from '../../../../src/modules/projects/utils/projects-feature'
import { useConversationExtensions } from '../../../../src/modules/enterprise_search/services/conversation/conversation-extensions'
import { behind, behindGuard, realGuards } from '../helpers/guarded-chat'
import { testAcl } from '../helpers/test-extensions'

const URI = process.env.MONGO_IT_URI
const describeIfMongo = URI ? describe : describe.skip
const oid = () => new mongoose.Types.ObjectId()

type Handler = (req: never, res: never, next: never) => Promise<void>

describeIfMongo('moving a chat between projects on a real MongoDB keeps who can read it', function () {
  this.timeout(60000)

  before(async () => {
    await mongoose.connect(URI as string, { dbName: `move_visibility_test_${Date.now()}` })
    await Promise.all([ChatSession.init(), Project.init()])
  })

  after(async () => {
    await mongoose.connection.dropDatabase()
    await mongoose.disconnect()
  })

  for (const policy of ['default', 'with access versions'] as const) {
    describe(`access policy: ${policy}`, () => {
      const orgId = oid()
      const owner = oid()
      const member = oid()
      const ids = {
        // P lets `member` read the chats visible to it, and starts new chats shared with its members.
        target: oid(),
        earlier: oid(),
        archived: oid(),
        deleted: oid(),
        otherOrg: oid(),
        // A project id with no project behind it.
        gone: oid(),
      }

      before(async () => {
        const project = (_id: mongoose.Types.ObjectId, fields: Record<string, unknown> = {}) => ({
          _id,
          orgId,
          userId: owner,
          name: 'Launch',
          chatSharing: 'members',
          projectChatAccess: 'editor',
          members: [{ principalType: 'user', principalId: member, role: 'viewer', addedBy: owner }],
          ...fields,
        })
        await Project.create([
          project(ids.target),
          project(ids.earlier),
          project(ids.archived, { isArchived: true }),
          project(ids.deleted, { isDeleted: true, deletedBy: owner }),
          project(ids.otherOrg, { orgId: oid() }),
        ] as never)
      })

      beforeEach(() => {
        if (policy !== 'default') useConversationExtensions({ acl: testAcl })
        sinon.stub(ProjectsFeature, 'isEnabled').resolves(true)
        sinon.stub(ProjectService, 'touchActivity').resolves()
      })

      afterEach(() => {
        sinon.restore()
        if (policy !== 'default') useConversationExtensions(undefined)
      })

      const stored = async (fields: Record<string, unknown>) => {
        const _id = oid()
        await ChatSession.collection.insertOne({
          _id,
          orgId,
          userId: owner,
          initiator: owner,
          title: 'Plans',
          sessionType: 'chat',
          isDeleted: false,
          isArchived: false,
          isShared: false,
          sharedWith: [],
          ...fields,
        } as never)
        return String(_id)
      }

      const request = (userId: mongoose.Types.ObjectId, conversationId: string, body: Record<string, unknown> = {}): never =>
        ({
          headers: {},
          params: { conversationId },
          body,
          query: {},
          user: { userId: String(userId), orgId: String(orgId) },
          context: { requestId: 'req-move' },
        }) as never

      const move = async (conversationId: string, projectId: string | null): Promise<void> => {
        const guards = realGuards()
        const res = { status: sinon.stub(), json: sinon.stub() }
        res.status.returns(res)
        const next = sinon.stub()
        await behindGuard(guards, 'linkProject', setConversationProject as unknown as Handler)(
          request(owner, conversationId, { projectId }),
          res as never,
          next as never,
        )
        if (next.called) throw next.firstCall.args[0]
        expect(res.status.firstCall.args[0]).to.equal(200)
      }

      /** Whether `member` gets past the read guard: the same check every read of the chat takes. */
      const memberReads = async (conversationId: string): Promise<boolean> => {
        const next = sinon.stub()
        let read = false
        await behind(realGuards().authorize('read', 'chat'), async () => {
          read = true
        })(request(member, conversationId), {} as never, next as never)
        return read && !next.called
      }

      const visibilityOf = async (conversationId: string) =>
        (await ChatSession.collection.findOne({ _id: new mongoose.Types.ObjectId(conversationId) }))?.projectVisibility

      it('keeps private chats private in a project whose new chats are shared, and a project-visible chat visible', async () => {
        const chats = {
          inNoProject: await stored({}),
          privateElsewhere: await stored({ projectId: ids.earlier, projectVisibility: 'private' }),
          archivedPrivate: await stored({ isArchived: true }),
          noVisibilityElsewhere: await stored({ projectId: ids.earlier }),
          projectVisibleElsewhere: await stored({ projectId: ids.earlier, projectVisibility: 'project' }),
          projectVisibleInArchivedProject: await stored({ projectId: ids.archived, projectVisibility: 'project' }),
        }
        for (const id of Object.values(chats)) await move(id, String(ids.target))

        const after: Record<string, { visibility: unknown; memberReads: boolean }> = {}
        for (const [name, id] of Object.entries(chats)) {
          after[name] = { visibility: await visibilityOf(id), memberReads: await memberReads(id) }
        }
        expect(after).to.deep.equal({
          inNoProject: { visibility: 'private', memberReads: false },
          privateElsewhere: { visibility: 'private', memberReads: false },
          archivedPrivate: { visibility: 'private', memberReads: false },
          noVisibilityElsewhere: { visibility: 'private', memberReads: false },
          projectVisibleElsewhere: { visibility: 'project', memberReads: true },
          projectVisibleInArchivedProject: { visibility: 'project', memberReads: true },
        })
        // Every chat landed in P, and the archived one is still archived.
        const docs = await ChatSession.collection.find({ _id: { $in: Object.values(chats).map((id) => new mongoose.Types.ObjectId(id)) } }).toArray()
        expect(docs.map((d) => String(d.projectId))).to.deep.equal(Object.values(chats).map(() => String(ids.target)))
        expect(docs.find((d) => String(d._id) === chats.archivedPrivate)?.isArchived).to.equal(true)
        const overAdmits = Object.entries(after).filter(([name, a]) => !name.startsWith('projectVisible') && a.memberReads)
        expect(overAdmits).to.have.length(0)
      })

      it('moves a chat marked visible to a project that is gone, deleted or of another org in as private', async () => {
        const chats = {
          noProject: await stored({ projectVisibility: 'project' }),
          goneProject: await stored({ projectId: ids.gone, projectVisibility: 'project' }),
          deletedProject: await stored({ projectId: ids.deleted, projectVisibility: 'project' }),
          otherOrgProject: await stored({ projectId: ids.otherOrg, projectVisibility: 'project' }),
        }
        // Nobody reads any of them through a project before the move.
        for (const id of Object.values(chats)) expect(await memberReads(id)).to.equal(false)

        for (const id of Object.values(chats)) await move(id, String(ids.target))

        const after: Record<string, { visibility: unknown; memberReads: boolean }> = {}
        for (const [name, id] of Object.entries(chats)) {
          after[name] = { visibility: await visibilityOf(id), memberReads: await memberReads(id) }
        }
        const privateUnread = { visibility: 'private', memberReads: false }
        expect(after).to.deep.equal({
          noProject: privateUnread,
          goneProject: privateUnread,
          deletedProject: privateUnread,
          otherOrgProject: privateUnread,
        })
      })

      it('a chat moved out of a project and back in comes back private', async () => {
        const id = await stored({ projectId: ids.target, projectVisibility: 'project' })
        expect(await memberReads(id), 'readable by the project before the move').to.equal(true)

        await move(id, null)
        expect(await visibilityOf(id)).to.equal(undefined)
        expect(await memberReads(id), 'out of the project').to.equal(false)

        await move(id, String(ids.target))
        expect(await visibilityOf(id)).to.equal('private')
        expect(await memberReads(id), 'back in the project').to.equal(false)
      })
    })
  }
})
