import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { ConversationSharing } from '../../../../../../src/modules/enterprise_search/services/conversation/sharing/conversation-sharing'
import { conversationExtensions } from '../../../../../../src/modules/enterprise_search/services/conversation/conversation-extensions'
import {
  CHAT_SECTION_CHANGED_EVENT,
  useChatReaders,
} from '../../../../../../src/modules/enterprise_search/utils/chat-section-change'
import { NotificationContainer } from '../../../../../../src/modules/notification/container/notification.container'
import { setConversationRepository } from '../../../../../../src/libs/repositories/conversation'
import { setUserRepository } from '../../../../../../src/libs/repositories/user'
import { setNotificationRepository } from '../../../../../../src/libs/repositories/notification'

/**
 * Sharing or unsharing a project chat tells, once saved, the open tabs of the people whose project sidebar it changes:
 * the owner's (the chat moves between "Shared chats" and "Your chats") and the people it was just shared with (it comes
 * into their list). Never the people it was taken from, who can no longer read it, and never its title or a message.
 * A chat in no project tells nobody.
 */
const ORG = '6b0e00000000000000000001'
const OWNER = '6b0e00000000000000000002'
const ANN = '6b0e00000000000000000003'
const BOB = '6b0e00000000000000000004'
const CHAT_ID = '6b0e00000000000000000005'
const PROJECT = '6b0e00000000000000000009'

// The share code may store a driver id rather than a string.
interface Row { userId: unknown; accessLevel: 'read' | 'write' }

class Chat {
  sharedWith: Row[] = []
  isShared = false
  rev = 0
  /** Fields of an agent's chat, or an archived one: what the read rule reads besides the rows. */
  extra: Record<string, unknown> = {}
  /** Reads of the chat outside a share's own write: the read check's. */
  checks = 0
  /** Every write is lost, as to a change that keeps landing first. */
  writesFail = false
  constructor(readonly projectId: string | undefined) {}

  doc() {
    return {
      _id: CHAT_ID,
      orgId: ORG,
      userId: OWNER,
      initiator: OWNER,
      title: 'Secret launch codename',
      isShared: this.isShared,
      sharedWith: this.sharedWith.map((r) => ({ ...r })),
      rev: this.rev,
      ...(this.projectId !== undefined && { projectId: this.projectId, projectVisibility: 'private' }),
      ...this.extra,
    }
  }

  private land(sharedWith: Row[], isShared: boolean | undefined) {
    if (this.writesFail) return null
    this.rev += 1
    this.sharedWith = sharedWith.map((r) => ({ userId: r.userId, accessLevel: r.accessLevel }))
    if (isShared !== undefined) this.isShared = isShared
    return this.doc()
  }

  /** Both repository shapes a share uses: by scope (findGranted / setSharing) and by ref (findSession / updateSession). */
  repo(): never {
    return {
      findGranted: async () => this.doc(),
      // The read check's own read: the chat as stored after the change.
      findLive: async () => {
        this.checks += 1
        return this.doc()
      },
      setSharing: async (_scope: unknown, _id: string, patch: { isShared?: boolean; sharedWith: Row[] }) =>
        this.land(patch.sharedWith, patch.isShared),
      findSession: async () => this.doc(),
      updateSession: async (_ref: unknown, patch: { set?: { sharedWith?: Row[]; isShared?: boolean } }) =>
        this.land(patch.set?.sharedWith ?? this.sharedWith, patch.set?.isShared),
    } as never
  }
}

describe('sharing a project chat tells the sidebars it changes', () => {
  const grant = (projectId?: string, agentKey?: string) =>
    ({
      session: {
        _id: CHAT_ID,
        orgId: ORG,
        userId: OWNER,
        initiator: OWNER,
        ...(projectId && { projectId }),
        ...(agentKey && { agentKey }),
      },
      role: 'owner',
      via: [{ type: 'owner' }],
      caller: { userId: OWNER, orgId: ORG },
    }) as never
  const identity = { userId: OWNER, orgId: ORG, requestKey: {} } as never
  const sharing = () => new ConversationSharing({} as never, false)
  let emitted: Array<{ room: string; event: string; data: unknown }>
  /** Every push to a person, whatever the event. */
  let pushedTo: string[]
  /** The people each inbox notice was stored for. */
  let noticesFor: string[]

  const announced = () => emitted.filter((e) => e.event === CHAT_SECTION_CHANGED_EVENT)

  beforeEach(() => {
    emitted = []
    pushedTo = []
    noticesFor = []
    sinon.stub(NotificationContainer, 'getNotificationService').returns({
      emitToRoom: (room: string, event: string, data: unknown) => {
        emitted.push({ room, event, data })
        return true
      },
      sendToUser: (userId: string) => {
        pushedTo.push(userId)
        return true
      },
    } as never)
    setUserRepository({
      listLiveByIds: async (_org: string, ids: string[]) => ids.map((_id) => ({ _id })),
      getAny: async () => ({ _id: OWNER, fullName: 'Owner' }),
    } as never)
    setNotificationRepository({
      insert: async (n: { assignedTo?: unknown }) => {
        noticesFor.push(String(n.assignedTo))
        return { _id: 'n', ...n }
      },
    } as never)
    const content = conversationExtensions().content
    sinon.stub(content, 'shared').resolves()
    sinon.stub(content, 'revoke').resolves()
    sinon.stub(content, 'unshared').resolves()
  })
  afterEach(() => {
    sinon.restore()
    useChatReaders(undefined)
    setConversationRepository()
    setUserRepository()
    setNotificationRepository()
  })

  it('a share tells the owner and the people newly given the chat, with its ids only', async () => {
    const chat = new Chat(PROJECT)
    chat.sharedWith = [{ userId: ANN, accessLevel: 'read' }]
    chat.isShared = true
    setConversationRepository(chat.repo())

    await sharing().share(grant(PROJECT), identity, [ANN, BOB])

    expect(chat.sharedWith.map((r) => String(r.userId)).sort(), 'the share was saved').to.deep.equal([ANN, BOB])
    // Ann already had it: Bob alone is new to it, and the owner's section may change.
    expect(announced().map((e) => e.room).sort()).to.deep.equal([OWNER, BOB].sort())
    for (const e of announced()) {
      expect(e.data).to.deep.equal({ conversationId: CHAT_ID, projectId: PROJECT })
      expect(JSON.stringify(e.data)).to.not.include('Secret')
    }
  })

  it('an unshare tells the owner alone, never the people taken out who can no longer read it', async () => {
    const chat = new Chat(PROJECT)
    chat.sharedWith = [{ userId: ANN, accessLevel: 'read' }, { userId: BOB, accessLevel: 'read' }]
    chat.isShared = true
    setConversationRepository(chat.repo())

    await sharing().unshare(grant(PROJECT), identity, [ANN, BOB])

    expect(chat.sharedWith, 'the unshare was saved').to.deep.equal([])
    expect(chat.isShared).to.equal(false)
    expect(announced()).to.deep.equal([
      { room: OWNER, event: CHAT_SECTION_CHANGED_EVENT, data: { conversationId: CHAT_ID, projectId: PROJECT } },
    ])
    expect(emitted.map((e) => e.room)).to.not.include.members([ANN, BOB])
    expect(pushedTo).to.not.include.members([ANN, BOB])
  })

  it('an unshare tells someone taken out who still reads the chat through its project: it changes section for them too', async () => {
    const chat = new Chat(PROJECT)
    chat.sharedWith = [{ userId: ANN, accessLevel: 'read' }, { userId: BOB, accessLevel: 'read' }]
    chat.isShared = true
    setConversationRepository(chat.repo())
    useChatReaders(async (_chat, ids) => ids.filter((id) => id !== ANN))

    await sharing().unshare(grant(PROJECT), identity, [ANN, BOB])

    expect(announced().map((e) => e.room).sort()).to.deep.equal([OWNER, BOB].sort())
  })

  it('a chat in no project tells nobody of a section change', async () => {
    const chat = new Chat(undefined)
    setConversationRepository(chat.repo())

    await sharing().share(grant(), identity, [ANN])
    expect(chat.sharedWith.map((r) => String(r.userId)), 'the share was saved').to.deep.equal([ANN])
    await sharing().unshare(grant(), identity, [ANN])
    expect(chat.sharedWith, 'the unshare was saved').to.deep.equal([])

    expect(announced()).to.deep.equal([])
  })

  it('a refused share tells nobody', async () => {
    const chat = new Chat(PROJECT)
    setConversationRepository(chat.repo())

    const refused = await sharing().share(grant(PROJECT), identity, ['not-an-id']).then(
      () => null,
      (error: unknown) => error,
    )
    expect(refused, 'the share was refused').to.not.equal(null)
    expect(chat.rev).to.equal(0)
    expect(announced()).to.deep.equal([])
  })

  it('an archived agent chat: the share is saved, but whoever the read rule does not let read it gets no event and no notice', async () => {
    const chat = new Chat(PROJECT)
    chat.extra = { agentKey: 'agent-1', sessionType: 'agent', isArchived: true }
    setConversationRepository(chat.repo())

    await sharing().share(grant(PROJECT, 'agent-1'), identity, [ANN])

    // Still saved: refusing it would change what sharing does.
    expect(chat.sharedWith.map((r) => String(r.userId)), 'the share was saved').to.deep.equal([ANN])
    expect(announced().map((e) => e.room)).to.deep.equal([OWNER])
    expect(emitted.map((e) => e.room)).to.not.include(ANN)
    expect(pushedTo).to.not.include(ANN)
    expect(noticesFor).to.not.include(ANN)
  })

  it('the same agent chat, not archived: the person it reached is told, and gets the notice', async () => {
    const chat = new Chat(PROJECT)
    chat.extra = { agentKey: 'agent-1', sessionType: 'agent' }
    setConversationRepository(chat.repo())

    await sharing().share(grant(PROJECT, 'agent-1'), identity, [ANN])

    expect(announced().map((e) => e.room).sort()).to.deep.equal([OWNER, ANN].sort())
    expect(noticesFor).to.deep.equal([ANN])
  })

  it("the readers are the override's own check's, asked once for the owner and everyone the share reached; its answer decides the notice too", async () => {
    const chat = new Chat(PROJECT)
    setConversationRepository(chat.repo())
    const asked: Array<{ chat: unknown; userIds: readonly string[] }> = []
    useChatReaders(async (stored, userIds) => {
      asked.push({ chat: stored, userIds })
      return userIds.filter((id) => id === OWNER || id === BOB)
    })

    await sharing().share(grant(PROJECT), identity, [ANN, BOB])

    expect(asked).to.deep.equal([{ chat: { orgId: ORG, conversationId: CHAT_ID }, userIds: [OWNER, ANN, BOB] }])
    expect(announced().map((e) => e.room).sort()).to.deep.equal([OWNER, BOB].sort())
    expect(noticesFor).to.deep.equal([BOB])
    // The override's check answered: the default rule read nothing.
    expect(chat.checks).to.equal(0)
  })

  it('an owner the check does not let read the chat is not told, of a share or of an unshare', async () => {
    const chat = new Chat(PROJECT)
    setConversationRepository(chat.repo())
    const asked: Array<readonly string[]> = []
    useChatReaders(async (_stored, userIds) => {
      asked.push(userIds)
      return userIds.filter((id) => id !== OWNER)
    })

    await sharing().share(grant(PROJECT), identity, [ANN])
    expect(chat.sharedWith.map((r) => String(r.userId)), 'the share was saved').to.deep.equal([ANN])
    expect(announced().map((e) => e.room)).to.deep.equal([ANN])
    expect(noticesFor).to.deep.equal([ANN])

    emitted = []
    await sharing().unshare(grant(PROJECT), identity, [ANN])
    expect(chat.sharedWith, 'the unshare was saved').to.deep.equal([])
    expect(announced().map((e) => e.room), 'this check admits Ann still').to.deep.equal([ANN])
    expect(asked).to.deep.equal([[OWNER, ANN], [OWNER, ANN]])
  })

  it('the default rule reads the chat once for all the people a share reached', async () => {
    const chat = new Chat(PROJECT)
    setConversationRepository(chat.repo())

    await sharing().share(grant(PROJECT), identity, [ANN, BOB])

    expect(chat.checks).to.equal(1)
    expect(announced().map((e) => e.room).sort()).to.deep.equal([OWNER, ANN, BOB].sort())
  })

  it('a share that told nobody new checks the owner alone, once; in no project it asks nothing', async () => {
    const chat = new Chat(PROJECT)
    chat.sharedWith = [{ userId: ANN, accessLevel: 'read' }]
    chat.isShared = true
    setConversationRepository(chat.repo())

    await sharing().share(grant(PROJECT), identity, [ANN])

    expect(chat.checks).to.equal(1)
    expect(announced().map((e) => e.room)).to.deep.equal([OWNER])

    const loose = new Chat(undefined)
    loose.sharedWith = [{ userId: ANN, accessLevel: 'read' }]
    loose.isShared = true
    setConversationRepository(loose.repo())
    await sharing().share(grant(), identity, [ANN])
    await sharing().unshare(grant(), identity, [ANN])
    expect(loose.checks).to.equal(0)
  })

  /** The chat's repository with its read check's own read failing the first `failures` times. */
  const failingReads = (chat: Chat, failures: number): never => {
    const repo = chat.repo() as { findLive: () => Promise<unknown> }
    const read = repo.findLive
    let left = failures
    repo.findLive = async () => {
      if (left-- > 0) {
        chat.checks += 1
        throw new Error('store down')
      }
      return read()
    }
    return repo as never
  }

  it('the default check failing after the share is saved still notifies the newly shared, who have a share row', async () => {
    const chat = new Chat(PROJECT)
    chat.sharedWith = [{ userId: BOB, accessLevel: 'read' }]
    chat.isShared = true
    setConversationRepository(failingReads(chat, Infinity))

    await sharing().share(grant(PROJECT), identity, [ANN, BOB])

    expect(chat.checks, 'the check was tried twice').to.equal(2)
    expect(noticesFor).to.deep.equal([ANN])
    expect(announced(), 'no sidebar is told of what could not be checked').to.deep.equal([])
  })

  it('a check that fails once is tried again, and tells everyone as usual', async () => {
    const chat = new Chat(PROJECT)
    setConversationRepository(failingReads(chat, 1))

    await sharing().share(grant(PROJECT), identity, [ANN])

    expect(chat.checks).to.equal(2)
    expect(noticesFor).to.deep.equal([ANN])
    expect(announced().map((e) => e.room).sort()).to.deep.equal([OWNER, ANN].sort())
  })

  it('a failed check of an archived agent chat notifies nobody: its share rows give no access', async () => {
    const chat = new Chat(PROJECT)
    chat.extra = { agentKey: 'agent-1', isArchived: true }
    setConversationRepository(failingReads(chat, Infinity))
    const archived = grant(PROJECT, 'agent-1') as unknown as { session: Record<string, unknown> }
    archived.session['isArchived'] = true

    await sharing().share(archived as never, identity, [ANN])

    expect(chat.sharedWith.map((r) => String(r.userId))).to.deep.equal([ANN])
    expect(noticesFor).to.deep.equal([])
  })

  it('another policy\'s check that fails, with no rule for who a share admits, tells nobody; share and unshare still answer', async () => {
    const chat = new Chat(PROJECT)
    setConversationRepository(chat.repo())
    useChatReaders(async () => {
      throw new Error('store down')
    })

    await sharing().share(grant(PROJECT), identity, [ANN])
    expect(chat.sharedWith.map((r) => String(r.userId))).to.deep.equal([ANN])
    await sharing().unshare(grant(PROJECT), identity, [ANN])
    expect(chat.sharedWith).to.deep.equal([])

    expect(announced()).to.deep.equal([])
    expect(noticesFor).to.deep.equal([])
  })

  it('a share whose write is never saved tells nobody, and asks nothing', async () => {
    const chat = new Chat(PROJECT)
    chat.writesFail = true
    setConversationRepository(chat.repo())

    const failed = await sharing().share(grant(PROJECT), identity, [ANN]).then(
      () => null,
      (error: unknown) => error,
    )

    expect(failed, 'the share failed').to.not.equal(null)
    expect(chat.sharedWith).to.deep.equal([])
    expect(emitted).to.deep.equal([])
    expect(pushedTo).to.deep.equal([])
    expect(noticesFor).to.deep.equal([])
    expect(chat.checks).to.equal(0)
  })
})
