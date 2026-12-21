/**
 * A seeded random walk of chat moves on a MongoDB replica set, through the real `linkProject` guard and handler, real
 * Project documents and the real project repository. Chats start in many states: in no project; private, visible or
 * with no visibility in a project; marked visible with no project, or in a project that is gone, deleted, archived or of
 * another org; archived; shared with a user; agent chats. After each move:
 *   - the stored visibility is the reference rule's (a move keeps the chat's visibility: it stays visible to the project
 *     only when it was visible to a live project of the org it is in now);
 *   - every user's read through the real default read guard is the reference's (an over-admit is counted);
 *   - the list filter every chat list uses agrees;
 *   - share rows are unchanged.
 * A move into a project the mover cannot open, or of an agent's chat into any project, is refused and changes nothing. Runs with the default access policy and
 * with one that keeps access versions. Needs MONGO_IT_URI (rs0); `test:itest` exits without it. MOVE_WALK_SEED replays
 * one seed.
 */
import 'reflect-metadata'
import { expect } from 'chai'
import mongoose, { Types } from 'mongoose'
import sinon from 'sinon'
import { setConversationProject } from '../../../../src/modules/enterprise_search/controller/es_controller'
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema'
import { Project } from '../../../../src/modules/projects/schema/project.schema'
import { ProjectService } from '../../../../src/modules/projects/services/project.service'
import { ProjectsFeature } from '../../../../src/modules/projects/utils/projects-feature'
import { useConversationExtensions } from '../../../../src/modules/enterprise_search/services/conversation/conversation-extensions'
import { accessFilter } from '../../../../src/libs/repositories/conversation/list/mongo'
import { AGENT_CHAT_NOT_IN_PROJECT_MESSAGE } from '../../../../src/modules/enterprise_search/utils/project-context'
import { behind, behindGuard, realGuards } from '../helpers/guarded-chat'
import { testAcl } from '../helpers/test-extensions'

const URI = process.env.MONGO_IT_URI
const SEEDS = process.env.MOVE_WALK_SEED ? [Number(process.env.MOVE_WALK_SEED)] : [1606902415, 382600778]
const STEPS = 60

/** mulberry32: the same seed gives the same walk. */
const rng = (seed: number) => () => {
  seed |= 0
  seed = (seed + 0x6d2b79f5) | 0
  let t = Math.imul(seed ^ (seed >>> 15), 1 | seed)
  t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
  return ((t ^ (t >>> 14)) >>> 0) / 4294967296
}

type Handler = (req: never, res: never, next: never) => Promise<void>

interface WalkChat {
  id: Types.ObjectId
  agentKey?: string
  projectId?: string
  visibility?: 'private' | 'project'
  sharedWithUser: boolean
  archived: boolean
}

;(URI ? describe : describe.skip)('a random walk of chat moves on a real MongoDB keeps the visibility of each chat', function () {
  this.timeout(600000)

  before(async () => {
    await mongoose.connect(URI as string, { dbName: `move_walk_test_${Date.now()}` })
    await Promise.all([ChatSession.init(), Project.init()])
  })

  after(async () => {
    await mongoose.connection.dropDatabase()
    await mongoose.disconnect()
  })

  for (const policy of ['default', 'with access versions'] as const) {
    for (const seed of SEEDS) {
      it(`access policy ${policy}, seed ${seed}: no over-admit, the stored visibility is the rule's, lists agree, rows unchanged`, async () => {
        if (policy !== 'default') useConversationExtensions({ acl: testAcl })
        sinon.stub(ProjectsFeature, 'isEnabled').resolves(true)
        sinon.stub(ProjectService, 'touchActivity').resolves()
        try {
          const r = rng(seed)
          const pick = <T>(xs: readonly T[]): T => xs[Math.floor(r() * xs.length)]!
          const oid = () => new Types.ObjectId()
          const org = oid()
          const orgId = String(org)
          const owner = oid(), m1 = oid(), m2 = oid(), m3 = oid(), sharee = oid(), outsider = oid(), stranger = oid()
          const users = { owner, m1, m2, m3, sharee, outsider }
          const project = (name: string, chatSharing: 'members' | 'private', members: Types.ObjectId[], fields: Record<string, unknown> = {}) =>
            Project.create({
              orgId: org,
              userId: owner,
              name,
              chatSharing,
              members: members.map((principalId) => ({ principalType: 'user', principalId, role: 'viewer', addedBy: owner })),
              ...fields,
            })
          const P1 = await project('P1', 'members', [m1])
          const P2 = await project('P2', 'members', [m2, m1])
          const P3 = await project('P3', 'private', [m3])
          // The mover is not a member of PX.
          const PX = await project('PX', 'members', [m3], { userId: stranger })
          // Projects a chat can sit in but not be moved into.
          const archived = await project('Archived', 'members', [m2], { isArchived: true })
          const deleted = await project('Deleted', 'members', [m1], { isDeleted: true, deletedBy: owner })
          const otherOrg = await project('Elsewhere', 'members', [m1], { orgId: oid() })
          const gone = oid()

          // The org's live projects and who reads their project-visible chats.
          const live = new Map<string, Types.ObjectId[]>([
            [String(P1._id), [owner, m1]],
            [String(P2._id), [owner, m2, m1]],
            [String(P3._id), [owner, m3]],
            [String(PX._id), [stranger, m3]],
            [String(archived._id), [owner, m2]],
          ])
          const projectsOf = (u: Types.ObjectId) =>
            [...live.entries()].filter(([, readers]) => readers.some((m) => m.equals(u))).map(([pid]) => pid)

          const starts: Array<Partial<WalkChat>> = [
            {},
            { projectId: String(P1._id), visibility: 'private' },
            { projectId: String(P1._id), visibility: 'project' },
            { projectId: String(P1._id) },
            { visibility: 'project' },
            { projectId: String(P3._id), visibility: 'project' },
            { projectId: String(gone), visibility: 'project' },
            { projectId: String(deleted._id), visibility: 'project' },
            { projectId: String(otherOrg._id), visibility: 'project' },
            { projectId: String(archived._id), visibility: 'project' },
            { archived: true },
            { archived: true, projectId: String(P1._id), visibility: 'project' },
            { sharedWithUser: true },
            { sharedWithUser: true, projectId: String(P1._id), visibility: 'private' },
            { agentKey: 'agent-a' },
            { agentKey: 'agent-a', projectId: String(P1._id), visibility: 'project' },
          ]
          const chats: WalkChat[] = []
          for (const start of starts) {
            const c: WalkChat = { id: oid(), sharedWithUser: false, archived: false, ...start }
            await ChatSession.collection.insertOne({
              _id: c.id,
              orgId: org,
              userId: owner,
              initiator: owner,
              title: 'Plans',
              sessionType: c.agentKey ? 'agent' : 'chat',
              ...(c.agentKey && { agentKey: c.agentKey }),
              isDeleted: false,
              isArchived: c.archived,
              isShared: c.sharedWithUser,
              sharedWith: c.sharedWithUser ? [{ userId: sharee, accessLevel: 'read' }] : [],
              ...(c.projectId !== undefined && { projectId: new Types.ObjectId(c.projectId) }),
              ...(c.visibility !== undefined && { projectVisibility: c.visibility }),
            } as never)
            chats.push(c)
          }

          const request = (u: Types.ObjectId, c: WalkChat, body: Record<string, unknown> = {}): never =>
            ({
              headers: {},
              params: { conversationId: String(c.id), ...(c.agentKey && { agentKey: c.agentKey }) },
              body,
              query: {},
              user: { userId: String(u), orgId },
              context: { requestId: 'move-walk' },
            }) as never
          const move = async (c: WalkChat, projectId: string | null) => {
            const res = { status: sinon.stub(), json: sinon.stub() }
            res.status.returns(res)
            const next = sinon.stub()
            await behindGuard(realGuards(), 'linkProject', setConversationProject as unknown as Handler, c.agentKey ? 'agent' : 'chat')(
              request(owner, c, { projectId }),
              res as never,
              next as never,
            )
            return next.called ? { err: next.firstCall.args[0] as unknown } : { status: res.status.firstCall.args[0] as number }
          }
          const reads = async (u: Types.ObjectId, c: WalkChat) => {
            const next = sinon.stub()
            let ok = false
            await behind(realGuards().authorize('read', c.agentKey ? 'agent' : 'chat'), async () => {
              ok = true
            })(request(u, c), {} as never, next as never)
            return ok && !next.called
          }
          const listed = async (u: Types.ObjectId, c: WalkChat) =>
            (await ChatSession.countDocuments({
              $and: [accessFilter(orgId, String(u), { kind: 'any', owned: true, shareRows: true, projectIds: projectsOf(u) }), { _id: c.id }],
            } as never)) === 1

          // The reference, written from the rule rather than the code.
          const visibilityAfterMove = (c: WalkChat): 'private' | 'project' =>
            c.visibility === 'project' && c.projectId !== undefined && live.has(c.projectId) ? 'project' : 'private'
          const shouldRead = (c: WalkChat, u: Types.ObjectId) => {
            if (u.equals(owner)) return true
            if (c.sharedWithUser && u.equals(sharee) && !(c.archived && c.agentKey)) return true
            if (c.visibility !== 'project' || c.projectId === undefined || c.archived) return false
            return (live.get(c.projectId) ?? []).some((m) => m.equals(u))
          }

          const tally = { overAdmits: 0, underAdmits: 0, listOver: 0, listUnder: 0, visibilityMismatch: 0, badRefusals: 0, rowChanges: 0 }
          const notes: string[] = []
          const note = (s: string) => notes.length < 20 && notes.push(s)
          const describeChat = (c: WalkChat) => JSON.stringify({ ...c, id: String(c.id) })
          for (let step = 0; step < STEPS; step++) {
            const c = pick(chats)
            const target = pick([String(P1._id), String(P2._id), String(P3._id), String(PX._id), null])
            const before = await ChatSession.collection.findOne({ _id: c.id })
            const out = await move(c, target)
            const after = await ChatSession.collection.findOne({ _id: c.id })
            if (target === String(PX._id)) {
              const unchanged = JSON.stringify({ ...after, aclVersion: 0 }) === JSON.stringify({ ...before, aclVersion: 0 })
              if (!('err' in out) || !unchanged) {
                tally.badRefusals++
                note(`step ${step}: a move into a project the mover cannot open was not refused cleanly`)
              }
              continue
            }
            if (c.agentKey && target !== null) {
              // An agent's chat is never put in a project; it can only leave one.
              const unchanged = JSON.stringify({ ...after, aclVersion: 0 }) === JSON.stringify({ ...before, aclVersion: 0 })
              if (!('err' in out) || (out.err as Error | undefined)?.message !== AGENT_CHAT_NOT_IN_PROJECT_MESSAGE || !unchanged) {
                tally.badRefusals++
                note(`step ${step}: a move of an agent's chat into a project was not refused cleanly`)
              }
              continue
            }
            if ('err' in out) {
              tally.badRefusals++
              note(`step ${step}: refused ${(out.err as Error | undefined)?.message ?? 'no error'}`)
              continue
            }
            if (target === null) {
              c.projectId = undefined
              c.visibility = undefined
            } else {
              c.visibility = visibilityAfterMove(c)
              c.projectId = target
            }
            if (after?.projectVisibility !== c.visibility || (after?.projectId ? String(after.projectId) : undefined) !== c.projectId) {
              tally.visibilityMismatch++
              note(`step ${step}: stored ${String(after?.projectVisibility)}, rule ${String(c.visibility)}`)
            }
            if (JSON.stringify(after?.sharedWith) !== JSON.stringify(before?.sharedWith) || after?.isShared !== before?.isShared) tally.rowChanges++
            for (const [name, u] of Object.entries(users)) {
              const want = shouldRead(c, u)
              const got = await reads(u, c)
              const inList = await listed(u, c)
              if (got && !want) {
                tally.overAdmits++
                note(`step ${step}: over-admit read ${name} ${describeChat(c)}`)
              }
              if (!got && want) {
                tally.underAdmits++
                note(`step ${step}: under-admit read ${name} ${describeChat(c)}`)
              }
              if (inList && !want) {
                tally.listOver++
                note(`step ${step}: over-admit list ${name} ${describeChat(c)}`)
              }
              if (!inList && want) tally.listUnder++
            }
          }
          expect({ ...tally, notes }).to.deep.equal({
            overAdmits: 0,
            underAdmits: 0,
            listOver: 0,
            listUnder: 0,
            visibilityMismatch: 0,
            badRefusals: 0,
            rowChanges: 0,
            notes: [],
          })
        } finally {
          sinon.restore()
          if (policy !== 'default') useConversationExtensions(undefined)
        }
      })
    }
  }
})
