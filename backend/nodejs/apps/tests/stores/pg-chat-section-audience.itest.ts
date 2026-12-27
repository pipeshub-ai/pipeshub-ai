/**
 * Who hears of a project chat's change, on PostgreSQL (PgBouncer, migrated schema), through the real
 * PgConversationRepository: the sharing write, the move route, and the read rule on the row as stored after the
 * change. A share row the read rule does not count (an agent chat its owner archived) gives no access, so its person
 * gets neither the sidebar event nor the "shared a chat with you" notice; the share itself still saves. Moving a chat
 * into or out of a project tells its owner and the people it is shared with who can read it.
 *
 * Needs PG_TEST_BINS, PG_TEST_PGBOUNCER and PG_TEST_MIGRATE_PYTHON (pg-store-harness), as `npm run test:pg-stores`
 * runs it.
 */
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { PgConversationRepository } from '../../src/libs/repositories/conversation/pg'
import { setConversationRepository } from '../../src/libs/repositories/conversation'
import { setUserRepository } from '../../src/libs/repositories/user'
import { setNotificationRepository } from '../../src/libs/repositories/notification'
import { ConversationSharing } from '../../src/modules/enterprise_search/services/conversation/sharing/conversation-sharing'
import { conversationExtensions } from '../../src/modules/enterprise_search/services/conversation/conversation-extensions'
import { NotificationContainer } from '../../src/modules/notification/container/notification.container'
import { realGuards } from '../modules/enterprise_search/helpers/guarded-chat'
import { setConversationContext } from '../../src/modules/enterprise_search/services/conversation/http/conversation-context'
import * as controller from '../../src/modules/enterprise_search/controller/es_controller'
import { CHAT_SECTION_CHANGED_EVENT, useChatReaders } from '../../src/modules/enterprise_search/utils/chat-section-change'
import { ProjectsFeature } from '../../src/modules/projects/utils/projects-feature'
import { ProjectService } from '../../src/modules/projects/services/project.service'
import { PG_BINS, PgStack, haveStack, inOrg, newId, startPgStack } from './pg-store-harness'

const suite = haveStack ? describe : describe.skip

for (const bin of PG_BINS.length ? PG_BINS : ['none']) {
  suite(`who hears of a project chat change, on PostgreSQL (${bin})`, function () {
    this.timeout(240_000)
    let stack: PgStack
    const repo = new PgConversationRepository()
    const saved = process.env.DOC_STORE
    const ORG = newId()
    const P = newId()
    const Q = newId()
    const AGENT = { kind: 'agent' as const, agentKey: 'agent-1' }
    const [owner, ann, bob, carol] = [newId(), newId(), newId(), newId()]
    let told: Array<{ room: string; data: unknown }>
    let notices: string[]
    let checks: Array<readonly string[]>

    before(async () => {
      stack = await startPgStack(bin, 'chat_section_audience', { pool: 4, clientPool: 16 })
    })
    after(async () => {
      await stack?.stop()
    })
    beforeEach(() => {
      told = []
      notices = []
      checks = []
      process.env.DOC_STORE = 'postgres'
      setConversationRepository(repo)
      setUserRepository({
        listLiveByIds: async (_org: string, ids: string[]) => ids.map((_id) => ({ _id })),
        getAny: async () => ({ _id: owner, fullName: 'Owner' }),
      } as never)
      setNotificationRepository({
        insert: async (n: { assignedTo?: unknown }) => {
          notices.push(String(n.assignedTo))
          return { _id: newId(), ...n }
        },
      } as never)
      sinon.stub(NotificationContainer, 'getNotificationService').returns({
        emitToRoom: (room: string, event: string, data: unknown) => {
          if (event === CHAT_SECTION_CHANGED_EVENT) told.push({ room, data })
          return true
        },
        sendToUser: () => true,
      } as never)
      useChatReaders(async (chat, userIds) => {
        checks.push(userIds)
        return realGuards().readersAmong(chat, userIds)
      })
      const content = conversationExtensions().content
      sinon.stub(content, 'shared').resolves()
      sinon.stub(content, 'revoke').resolves()
      sinon.stub(content, 'unshared').resolves()
      sinon.stub(ProjectsFeature, 'assertEnabled').resolves()
      sinon.stub(ProjectService, 'touchActivity').resolves()
      sinon.stub(ProjectService, 'assertNotArchived').returns()
      sinon.stub(ProjectService, 'assertAccess').callsFake(async () => ({ role: 'owner', project: {} }) as never)
    })
    afterEach(() => {
      if (saved === undefined) delete process.env.DOC_STORE
      else process.env.DOC_STORE = saved
      useChatReaders(undefined)
      sinon.restore()
      setConversationRepository()
      setUserRepository()
      setNotificationRepository()
    })

    const asOwner = <T>(fn: () => Promise<T>) => inOrg(ORG, fn, owner)
    const seed = (extra: Record<string, unknown> = {}) =>
      asOwner(async () => (await repo.createSession({ orgId: ORG, userId: owner, initiator: owner, title: 'Secret launch codename', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat', projectId: P, projectVisibility: 'private', ...extra } as never))._id)
    const rowOf = (sid: string, scope: { kind: 'chat' } | typeof AGENT = { kind: 'chat' }) =>
      asOwner(async () => (await repo.findLive(scope as never, sid, ORG))!)
    const grantOf = async (sid: string, scope?: typeof AGENT) => {
      const s = await rowOf(sid, scope)
      return { session: s, role: 'owner', via: [{ type: 'owner', ref: owner, role: 'owner' }], caller: { userId: owner, orgId: ORG, teamIds: [] } } as never
    }
    const identity = { userId: owner, orgId: ORG, requestKey: {} } as never
    const share = async (sid: string, ids: string[], scope?: typeof AGENT) =>
      asOwner(async () => new ConversationSharing({} as never, true).share(await grantOf(sid, scope), identity, ids))
    const rooms = (projectId = P) =>
      told.filter((t) => (t.data as { projectId: string }).projectId === projectId).map((t) => t.room).sort()
    const moveTo = async (sid: string, projectId: string | null) => {
      const req = { user: { userId: owner, orgId: ORG }, params: { conversationId: sid }, body: { projectId }, context: { requestId: 'audience' } } as never
      setConversationContext(req, { grant: await grantOf(sid) } as never)
      let status = 0
      let failure: unknown
      const res = { status: (x: number) => ((status = x), res), json: () => res } as never
      await asOwner(() => controller.setConversationProject(req, res, ((e?: unknown) => (failure = e)) as never) as Promise<void>)
      expect(failure, String(failure)).to.equal(undefined)
      expect(status).to.equal(200)
    }

    it('an archived agent chat in a project: the share saves, but Ann, whom the read rule refuses, gets no event and no notice', async () => {
      const sid = await seed({ sessionType: 'agent', agentKey: AGENT.agentKey })
      await asOwner(async () => repo.setArchived(AGENT as never, sid, ORG, { by: owner }))
      await share(sid, [ann], AGENT)

      const stored = (await rowOf(sid, AGENT)) as { sharedWith?: Array<{ userId: unknown }> }
      expect((stored.sharedWith ?? []).map((r) => String(r.userId))).to.deep.equal([ann])
      expect(rooms()).to.deep.equal([owner])
      expect(notices).to.deep.equal([])
    })

    it('the same agent chat not archived: Ann is told and gets her notice', async () => {
      const sid = await seed({ sessionType: 'agent', agentKey: AGENT.agentKey })
      await share(sid, [ann], AGENT)
      expect(rooms()).to.deep.equal([ann, owner].sort())
      expect(notices).to.deep.equal([ann])
    })

    it('one read check for everyone a share reached, never for someone already in it, and payloads of ids only', async () => {
      const sid = await seed()
      await share(sid, [bob])
      told = []
      notices = []
      checks = []
      const findLive = sinon.spy(repo, 'findLive')
      await share(sid, [ann, bob, carol])
      expect(checks).to.deep.equal([[owner, ann, carol]])
      expect(rooms()).to.deep.equal([owner, ann, carol].sort())
      for (const t of told) expect(t.data).to.deep.equal({ conversationId: sid, projectId: P })
      expect(notices.sort()).to.deep.equal([ann, carol].sort())
      // The grant's read, the write's read, and one read for the check.
      expect(findLive.callCount).to.be.at.most(3)
    })

    it('into a project, out of it, and from one to another: the owner and the people who can read it, of each project', async () => {
      const sid = await seed({ projectId: undefined, projectVisibility: undefined })
      await share(sid, [ann])
      told = []
      checks = []

      await moveTo(sid, P)
      expect(rooms(P)).to.deep.equal([ann, owner].sort())
      expect(told).to.have.length(2)
      told = []
      await moveTo(sid, Q)
      expect(rooms(P)).to.deep.equal([ann, owner].sort())
      expect(rooms(Q)).to.deep.equal([ann, owner].sort())
      told = []
      await moveTo(sid, null)
      expect(rooms(Q)).to.deep.equal([ann, owner].sort())
      expect(told).to.have.length(2)
      expect(checks).to.deep.equal([[owner, ann], [owner, ann], [owner, ann]])
      expect(JSON.stringify(told)).to.not.include('Secret')
    })

    it('a move of an agent chat its owner archived tells the owner alone', async () => {
      const sid = await seed({ sessionType: 'agent', agentKey: AGENT.agentKey })
      await share(sid, [ann], AGENT)
      await asOwner(async () => repo.setArchived(AGENT as never, sid, ORG, { by: owner }))
      told = []
      const req = { user: { userId: owner, orgId: ORG }, params: { conversationId: sid, agentKey: AGENT.agentKey }, body: { projectId: null }, context: { requestId: 'audience' } } as never
      setConversationContext(req, { grant: await grantOf(sid, AGENT) } as never)
      let failure: unknown
      const res = { status: () => res, json: () => res } as never
      await asOwner(() => controller.setConversationProject(req, res, ((e?: unknown) => (failure = e)) as never) as Promise<void>)
      expect(failure, String(failure)).to.equal(undefined)
      expect(rooms(P)).to.deep.equal([owner])
    })
  })
}
