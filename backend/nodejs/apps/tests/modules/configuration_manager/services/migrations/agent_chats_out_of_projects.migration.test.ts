import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { AgentChatsOutOfProjectsMigration } from '../../../../../src/modules/configuration_manager/services/migrations/agent_chats_out_of_projects.migration'
import type { AgentSessionInProject, ConversationRepository } from '../../../../../src/libs/repositories/conversation'
import { useConversationExtensions } from '../../../../../src/modules/enterprise_search/services/conversation/conversation-extensions'
import { testAcl } from '../../../enterprise_search/helpers/test-extensions'
import { createMockLogger } from '../../../../helpers/mock-logger'
import { NotificationContainer } from '../../../../../src/modules/notification/container/notification.container'
import { CHAT_SECTION_CHANGED_EVENT, useChatReaders } from '../../../../../src/modules/enterprise_search/utils/chat-section-change'

const hex = (n: number): string => n.toString(16).padStart(24, '0')

/**
 * An in-memory store of agent chats in projects, paged by id as the stores are. `stale` gives the project a page lists
 * for a chat whose project changed after the page was read (the store holds the real one).
 */
function fakeRepo(
  chats: AgentSessionInProject[],
  failing: ReadonlySet<string> = new Set(),
  stale: ReadonlyMap<string, string> = new Map(),
) {
  const inProject = new Map(chats.map((c) => [c.id, c]))
  const moves: Array<{ id: string; projectId: string; accessUpdate: Record<string, unknown> }> = []
  const reads: string[] = []
  const repo = {
    listAgentSessionsInProjects: async (after: string | null, limit: number) =>
      [...inProject.values()]
        .filter((c) => after === null || c.id > after)
        .sort((a, b) => (a.id < b.id ? -1 : 1))
        .slice(0, limit)
        .map((c) => (stale.has(c.id) ? { ...c, projectId: stale.get(c.id)! } : c)),
    findAgentSessionInProject: async (orgId: string, id: string) => {
      reads.push(id)
      const c = inProject.get(id)
      return c !== undefined && c.orgId === orgId ? c : null
    },
    moveAgentSessionOutOfProject: async (session: { id: string; projectId: string }, accessUpdate: Record<string, unknown>) => {
      if (failing.has(session.id)) throw new Error('store down')
      const chat = inProject.get(session.id)
      if (!chat || chat.projectId !== session.projectId) return false
      // A failed chat stays listed, so a page after it must still be reached by id.
      inProject.delete(session.id)
      moves.push({ id: session.id, projectId: session.projectId, accessUpdate })
      return true
    },
  } as unknown as ConversationRepository
  return { repo, moves, reads, left: () => [...inProject.keys()], drop: (id: string) => inProject.delete(id) }
}

const chat = (n: number, over: Partial<AgentSessionInProject> = {}): AgentSessionInProject => ({
  orgId: hex(1000),
  id: hex(n),
  userId: hex(2000),
  agentKey: 'agent-1',
  projectId: hex(3000),
  hasMembers: false,
  ...over,
})

describe('AgentChatsOutOfProjectsMigration', () => {
  beforeEach(() => useConversationExtensions({ acl: testAcl }))
  afterEach(() => {
    useConversationExtensions(undefined)
    sinon.restore()
  })

  it('moves every agent chat out across pages, with the unlink access-version bump, and counts them', async () => {
    const chats = [
      chat(1, { projectVisibility: 'project' }),
      chat(2, { projectVisibility: 'private', hasMembers: true }),
      chat(3),
      chat(4, { projectVisibility: 'project', hasMembers: true }),
      chat(5),
    ]
    const { repo, moves, reads, left } = fakeRepo(chats)
    const logger = createMockLogger()
    // Five chats over pages of two: the run has to page.
    expect(chats.length).to.be.greaterThan(2)

    const result = await new AgentChatsOutOfProjectsMigration(logger as never, repo, 2).run()

    expect(result).to.deep.equal({ found: 5, projectReadable: 2, withMembers: 2, moved: 5, skipped: 0, errored: 0 })
    expect(left()).to.deep.equal([])
    expect(moves.map((m) => m.id)).to.deep.equal(chats.map((c) => c.id))
    // Nothing missed, so nothing was read again.
    expect(reads).to.deep.equal([])
    // The policy's own bump, in the shape the policy gives it.
    for (const m of moves) expect(m.accessUpdate).to.deep.equal(testAcl.versionBump())
    const counts = logger.info.getCalls().find((c) => c.args[0] === 'project.agent_chats_moved_out')
    expect(counts?.args[1]).to.deep.equal({ found: 5, project_readable: 2, with_members: 2, moved: 5, skipped: 0, errored: 0 })
    const listed = logger.info.getCalls().filter((c) => c.args[0] === 'project.agent_chat_with_members_moved_out')
    expect(listed.map((c) => c.args[1].conversation_id)).to.deep.equal([hex(2), hex(4)])
  })

  it('leaves the write to an access policy that moves chats out itself', async () => {
    const chats = [chat(1, { projectVisibility: 'project' }), chat(2), chat(3, { hasMembers: true })]
    const { repo, moves } = fakeRepo(chats)
    const asked: Array<{ id: string; projectId: string }> = []
    // Its own write, as its store keeps the access version.
    const moveAgentChatOutOfProject = async (s: { id: string; projectId: string }) => {
      asked.push({ id: s.id, projectId: s.projectId })
      return true
    }
    useConversationExtensions({ acl: { ...testAcl, moveAgentChatOutOfProject } } as never)

    const result = await new AgentChatsOutOfProjectsMigration(createMockLogger() as never, repo, 2).run()

    expect(asked).to.deep.equal(chats.map((c) => ({ id: c.id, projectId: c.projectId })))
    expect(moves, 'the repository write is not used beside the policy\'s own').to.deep.equal([])
    expect(result).to.deep.equal({ found: 3, projectReadable: 1, withMembers: 1, moved: 3, skipped: 0, errored: 0 })
  })

  it('reads a chat again and moves it when its project changed after the page was read', async () => {
    const chats = [chat(1), chat(2, { projectId: hex(3001), hasMembers: true }), chat(3)]
    // The page lists chat 2 in the project it was in before another server moved it (the store holds hex(3001)).
    const { repo, moves, reads, left } = fakeRepo(chats, new Set(), new Map([[hex(2), hex(3000)]]))
    const logger = createMockLogger()
    const listed = await repo.listAgentSessionsInProjects(null, 10)
    expect(listed.find((c) => c.id === hex(2))?.projectId, 'the page is stale for chat 2').to.equal(hex(3000))

    const result = await new AgentChatsOutOfProjectsMigration(logger as never, repo, 2).run()

    expect(reads, 'only the missed chat is read again').to.deep.equal([hex(2)])
    expect(moves.map((m) => [m.id, m.projectId])).to.deep.equal([[hex(1), hex(3000)], [hex(2), hex(3001)], [hex(3), hex(3000)]])
    expect(left()).to.deep.equal([])
    expect(result).to.deep.equal({ found: 3, projectReadable: 0, withMembers: 1, moved: 3, skipped: 0, errored: 0 })
    // The per-chat line names the project it was moved out of.
    const listedOut = logger.info.getCalls().filter((c) => c.args[0] === 'project.agent_chat_with_members_moved_out')
    expect(listedOut.map((c) => c.args[1])).to.deep.equal([{ conversation_id: hex(2), org_id: hex(1000), project_id: hex(3001) }])
  })

  it('counts a chat it still cannot move as skipped, so found is moved + skipped + errored', async () => {
    const chats = [chat(1), chat(2), chat(3), chat(4)]
    const { repo, reads, drop } = fakeRepo(chats)
    const asked: string[] = []
    // Chat 2 keeps changing (its revision moves before every write); chat 3 left its project before the write; chat 4 fails.
    const moveAgentChatOutOfProject = async (s: { id: string }) => {
      asked.push(s.id)
      if (s.id === hex(4)) throw new Error('store down')
      if (s.id === hex(3)) {
        drop(s.id)
        return false
      }
      return s.id !== hex(2)
    }
    useConversationExtensions({ acl: { ...testAcl, moveAgentChatOutOfProject } } as never)
    const logger = createMockLogger()

    const result = await new AgentChatsOutOfProjectsMigration(logger as never, repo, 3).run()

    // Chat 2 is tried twice (read again in between, still in a project); chat 3 once (read again: in no project).
    expect(asked).to.deep.equal([hex(1), hex(2), hex(2), hex(3), hex(4)])
    expect(reads).to.deep.equal([hex(2), hex(3)])
    expect(result).to.deep.equal({ found: 4, projectReadable: 0, withMembers: 0, moved: 1, skipped: 2, errored: 1 })
    expect(result.moved + result.skipped + result.errored).to.equal(result.found)
    const counts = logger.info.getCalls().find((c) => c.args[0] === 'project.agent_chats_moved_out')
    expect(counts?.args[1]).to.deep.equal({ found: 4, project_readable: 0, with_members: 0, moved: 1, skipped: 2, errored: 1 })
    const skippedAt = (level: sinon.SinonStub): unknown[] =>
      level.getCalls().filter((c) => c.args[0] === 'project.agent_chat_move_out_skipped').map((c) => c.args[1])
    expect(skippedAt(logger.warn as sinon.SinonStub)).to.deep.equal([{ conversation_id: hex(2), org_id: hex(1000), still_in_project: true }])
    // Already out of its project (another server moved or deleted it): nothing is left to look at.
    expect(skippedAt(logger.info as sinon.SinonStub)).to.deep.equal([{ conversation_id: hex(3), org_id: hex(1000), still_in_project: false }])
  })

  it('keeps going past a chat it cannot move, and reports it', async () => {
    const { repo, left } = fakeRepo([chat(1), chat(2), chat(3)], new Set([hex(2)]))
    const logger = createMockLogger()

    const result = await new AgentChatsOutOfProjectsMigration(logger as never, repo, 1).run()

    expect(result).to.include({ found: 3, moved: 2, skipped: 0, errored: 1 })
    expect(left()).to.deep.equal([hex(2)])
    const failed = logger.error.getCalls().find((c) => c.args[0] === 'project.agent_chat_move_out_failed')
    expect(failed?.args[1]).to.include({ conversation_id: hex(2), error_type: 'Error' })
  })

  it('writes nothing when no agent chat is in a project', async () => {
    const { repo, moves } = fakeRepo([])
    const result = await new AgentChatsOutOfProjectsMigration(createMockLogger() as never, repo).run()
    expect(result).to.deep.equal({ found: 0, projectReadable: 0, withMembers: 0, moved: 0, skipped: 0, errored: 0 })
    expect(moves).to.deep.equal([])
  })

  describe('tells people the chat left the project sidebar, as an unlink does', () => {
    let emitted: Array<{ room: string; event: string; data: unknown }>
    beforeEach(() => {
      emitted = []
      sinon.stub(NotificationContainer, 'getNotificationService').returns({
        emitToRoom: (room: string, event: string, data: unknown) => {
          emitted.push({ room, event, data })
          return true
        },
      } as never)
    })
    afterEach(() => useChatReaders(undefined))

    it('the owner and the named people who can still read it, in the project it left; nobody else', async () => {
      const owner = hex(2000)
      const kept = hex(2001)
      const dropped = hex(2002)
      const { repo } = fakeRepo([chat(1, { hasMembers: true }), chat(2)])
      const found: string[] = []
      ;(repo as unknown as { findById: (id: string) => Promise<unknown> }).findById = async (id: string) => {
        found.push(id)
        return { _id: id, sharedWith: [{ userId: kept, accessLevel: 'write' }, { userId: dropped, accessLevel: 'read' }] }
      }
      const asked: Array<{ chat: unknown; ids: readonly string[] }> = []
      useChatReaders(async (c, ids) => {
        asked.push({ chat: c, ids })
        return ids.filter((id) => id !== dropped)
      })

      await new AgentChatsOutOfProjectsMigration(createMockLogger() as never, repo, 10).run()

      // Only the chat with people is read again for its rows.
      expect(found).to.deep.equal([hex(1)])
      expect(asked).to.deep.equal([
        { chat: { orgId: hex(1000), conversationId: hex(1), agentKey: 'agent-1' }, ids: [owner, kept, dropped] },
        { chat: { orgId: hex(1000), conversationId: hex(2), agentKey: 'agent-1' }, ids: [owner] },
      ])
      const project = hex(3000)
      expect(emitted).to.deep.equal([
        { room: owner, event: CHAT_SECTION_CHANGED_EVENT, data: { conversationId: hex(1), projectId: project } },
        { room: kept, event: CHAT_SECTION_CHANGED_EVENT, data: { conversationId: hex(1), projectId: project } },
        { room: owner, event: CHAT_SECTION_CHANGED_EVENT, data: { conversationId: hex(2), projectId: project } },
      ])
    })

    it('a failed read of its people still leaves the chat moved, tells nobody and logs ids only', async () => {
      const { repo, moves } = fakeRepo([chat(1, { hasMembers: true })])
      ;(repo as unknown as { findById: () => Promise<unknown> }).findById = async () => {
        throw new Error('store down: secret text')
      }
      const logger = createMockLogger()

      const result = await new AgentChatsOutOfProjectsMigration(logger as never, repo, 10).run()

      expect(result.moved).to.equal(1)
      expect(moves.map((m) => m.id)).to.deep.equal([hex(1)])
      expect(emitted).to.deep.equal([])
      const warned = (logger.warn as sinon.SinonStub).getCalls().map((c) => c.args)
      expect(warned).to.deep.equal([
        ['project.agent_chat_move_out_announce_failed', { conversation_id: hex(1), org_id: hex(1000), error_type: 'Error' }],
      ])
    })
  })
})
