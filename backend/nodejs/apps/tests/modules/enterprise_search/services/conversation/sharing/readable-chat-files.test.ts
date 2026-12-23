import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { Types } from 'mongoose'
import { DefaultConversationGuards } from '../../../../../../src/modules/enterprise_search/services/conversation/http/default-conversation-guards'
import { readableChatFiles } from '../../../../../../src/modules/enterprise_search/services/conversation/sharing/readable-chat-files'
import { READABLE_CHAT_FILES_MAX } from '../../../../../../src/modules/enterprise_search/validators/es_validators'
import { setConversationRepository, type ConversationRepository } from '../../../../../../src/libs/repositories/conversation'
import { setProjectRepository, type ProjectRepository } from '../../../../../../src/libs/repositories/project'

/** Which files of shared chats a person may open now, by the real read rule over stored chats and projects. */

const id = (): string => String(new Types.ObjectId())
const ORG = id(), OTHER_ORG = id()
const ANN = id(), BOB = id(), CAROL = id(), EVE = id()
const PROJECT = id(), TEAM = 'team-1'

interface Chat {
  _id: string
  orgId: string
  userId: string
  agentKey?: string
  files: string[]
  [field: string]: unknown
}

describe('files a person may open through a chat', () => {
  let chats: Chat[]
  let projects: Array<Record<string, unknown>>
  let holding: sinon.SinonStub

  /** Bob's chat in Ann's project, open to the project's members, with a file in it. */
  const projectChat = (over: Partial<Chat> = {}): Chat => ({
    _id: id(), orgId: ORG, userId: BOB, initiator: BOB, isDeleted: false, isShared: false, sharedWith: [],
    projectId: PROJECT, projectVisibility: 'project', files: ['file-1'], ...over,
  })
  const sharedChat = (over: Partial<Chat> = {}): Chat =>
    projectChat({ projectId: undefined, projectVisibility: undefined, isShared: true, sharedWith: [{ userId: CAROL, accessLevel: 'read' }], ...over })
  const project = (members: unknown[], over: Record<string, unknown> = {}) => ({
    _id: PROJECT, orgId: ORG, userId: ANN, visibility: 'private', projectChatAccess: 'viewer', aclVersion: 1, members, ...over,
  })
  const member = (principalId: string, principalType = 'user') => ({ principalType, principalId, role: 'viewer' })

  beforeEach(() => {
    chats = []
    projects = []
    holding = sinon.stub().callsFake(async (orgId: string, ownerId: string, asked: { recordIds: string[]; sessionIds: string[] }) =>
      chats
        .filter((c) => c.orgId === orgId && c.userId === ownerId && !c.isDeleted)
        .map((c) => ({ sessionId: c._id, ...(c.agentKey && { agentKey: c.agentKey }), recordIds: c.files.filter((f) => asked.recordIds.includes(f)) }))
        .filter((c) => c.recordIds.length > 0 || asked.sessionIds.includes(c.sessionId)),
    )
    setConversationRepository({
      listOwnedChatsHolding: holding,
      findLive: async (scope: { kind: string; agentKey?: string }, chatId: string, orgId: string) =>
        chats.find((c) => c._id === chatId && c.orgId === orgId && !c.isDeleted && (scope.kind === 'agent' ? c.agentKey === scope.agentKey : !c.agentKey)) ?? null,
    } as unknown as ConversationRepository)
    setProjectRepository({
      getLive: async (projectId: string) => projects.find((p) => p._id === projectId) ?? null,
    } as unknown as ProjectRepository)
  })
  afterEach(() => {
    sinon.restore()
    setConversationRepository()
    setProjectRepository()
  })

  const ask = async (
    { reader = CAROL, owner = BOB, teamIds = [] as string[], orgId = ORG as unknown, recordId = 'file-1', conversationId }: {
      reader?: string; owner?: string; teamIds?: string[]; orgId?: unknown; recordId?: string; conversationId?: string
    } = {},
  ): Promise<string[]> => {
    const guards = new DefaultConversationGuards({ projects: {} } as never)
    let failure: unknown
    let answer: { readable: string[] } | undefined
    const res = { status: () => res, json: (body: { readable: string[] }) => ((answer = body), res) }
    const body = { readerId: reader, teamIds, files: [{ recordId, ownerId: owner, ...(conversationId && { conversationId }) }] }
    await readableChatFiles(guards)({ tokenPayload: { orgId }, body } as never, res as never, ((e: unknown) => (failure = e)) as never)
    if (failure) throw failure
    return answer!.readable
  }

  it('a member of the project opens a file of its chat, until they are taken out', async () => {
    chats = [projectChat()]
    projects = [project([member(CAROL)])]
    expect(await ask()).to.deep.equal(['file-1'])
    projects = [project([])]
    expect(await ask()).to.deep.equal([])
  })

  it('a team opens it while the team is in the project and the person is in the team', async () => {
    chats = [projectChat()]
    projects = [project([member(TEAM, 'team')])]
    expect(await ask({ teamIds: [TEAM] })).to.deep.equal(['file-1'])
    expect(await ask({ teamIds: [] }), 'left the team').to.deep.equal([])
    projects = [project([])]
    expect(await ask({ teamIds: [TEAM] }), 'the team was taken out').to.deep.equal([])
  })

  it('the chat made private, moved to a project of others, taken out of the project, archived or deleted closes it', async () => {
    projects = [project([member(CAROL)])]
    for (const change of [
      { projectVisibility: 'private' },
      { projectId: id() },
      { projectId: undefined, projectVisibility: undefined },
      { isArchived: true },
      { isDeleted: true },
    ]) {
      chats = [projectChat(change)]
      expect(await ask(), JSON.stringify(change)).to.deep.equal([])
    }
  })

  it('a chat shared with the person opens it, until the share ends', async () => {
    chats = [sharedChat()]
    expect(await ask()).to.deep.equal(['file-1'])
    chats = [sharedChat({ sharedWith: [] })]
    expect(await ask()).to.deep.equal([])
    chats = [sharedChat({ isShared: false })]
    expect(await ask()).to.deep.equal([])
  })

  it('another chat they can still open keeps it open', async () => {
    chats = [projectChat({ projectVisibility: 'private' }), sharedChat()]
    expect(await ask()).to.deep.equal(['file-1'])
  })

  it("an agent's chat opens its files as the chat itself does", async () => {
    chats = [sharedChat({ agentKey: 'agent-1', sessionType: 'agent' })]
    expect(await ask()).to.deep.equal(['file-1'])
    chats = [sharedChat({ agentKey: 'agent-1', sessionType: 'agent', isArchived: true })]
    expect(await ask()).to.deep.equal([])
  })

  it('a made file goes by the chat it was made in', async () => {
    const chat = sharedChat({ files: [] })
    chats = [chat]
    expect(await ask({ recordId: 'made-1', conversationId: chat._id })).to.deep.equal(['made-1'])
    chats = [{ ...chat, sharedWith: [] }]
    expect(await ask({ recordId: 'made-1', conversationId: chat._id })).to.deep.equal([])
  })

  it("a file's id in a chat of someone who does not own it opens nothing", async () => {
    // Eve names Bob's file in a message of her own chat and shares that chat.
    chats = [sharedChat({ userId: EVE, initiator: EVE })]
    expect(await ask()).to.deep.equal([])
    expect(await ask({ conversationId: chats[0]!._id })).to.deep.equal([])
  })

  it('answers nothing across organizations, whichever id is of another one', async () => {
    projects = [project([member(CAROL)])]
    chats = [projectChat({ orgId: OTHER_ORG })]
    expect(await ask(), "another org's chat").to.deep.equal([])
    chats = [projectChat()]
    expect(await ask({ orgId: OTHER_ORG }), "asked for another org").to.deep.equal([])
    expect(await ask({ reader: EVE }), "a person of another org").to.deep.equal([])
    expect(await ask({ recordId: 'other-org-file' }), "another org's file").to.deep.equal([])
    chats = [projectChat()]
    projects = [project([member(CAROL)], { orgId: OTHER_ORG })]
    expect(await ask(), "another org's project").to.deep.equal([])
  })

  it('takes the org from the token alone, and refuses a call without one or past the limit', async () => {
    const refused = async (work: Promise<unknown>): Promise<unknown> => work.then(() => 'answered', (e: { statusCode?: number }) => e.statusCode)
    expect(await refused(ask({ orgId: '' }))).to.equal(400)
    expect(await refused(ask({ orgId: null }))).to.equal(400)
    const guards = new DefaultConversationGuards({ projects: {} } as never)
    const failures: Array<{ statusCode?: number }> = []
    const files = Array.from({ length: READABLE_CHAT_FILES_MAX + 1 }, (_, i) => ({ recordId: `r${i}`, ownerId: BOB }))
    for (const body of [{ readerId: CAROL, teamIds: [], files }, { readerId: CAROL, teamIds: [], files: files.slice(0, 1), orgId: OTHER_ORG }]) {
      await readableChatFiles(guards)({ tokenPayload: { orgId: ORG }, body } as never, {} as never, ((e: { statusCode?: number }) => failures.push(e)) as never)
    }
    expect(failures.map((e) => e.statusCode)).to.deep.equal([400, 400])
    expect(holding.neverCalledWith(OTHER_ORG)).to.equal(true)
  })

  it('a store that can not answer is an error, never an empty answer', async () => {
    holding.rejects(new Error('store down'))
    const outcome = await ask().then(() => 'answered', (e: Error) => e.message)
    expect(outcome).to.equal('store down')
  })
})
