import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { Types } from 'mongoose'
import { DefaultConversationGuards } from '../../../../../../src/modules/enterprise_search/services/conversation/http/default-conversation-guards'
import { CHATS_PER_FILE_MAX, readableChatFiles } from '../../../../../../src/modules/enterprise_search/services/conversation/sharing/readable-chat-files'
import { READABLE_CHAT_FILES_MAX } from '../../../../../../src/modules/enterprise_search/validators/es_validators'
import { setConversationRepository, type ConversationRepository } from '../../../../../../src/libs/repositories/conversation'
import { chatsHolding, whoPutFiles, type FileRow } from '../../../../../../src/libs/repositories/conversation/chat-files'
import type { ChatFileRef } from '../../../../../../src/libs/repositories/conversation/types'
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
  /** Attached by the chat's owner in its first message. */
  files: string[]
  /** What later messages attach or cite. */
  rows?: Array<Omit<FileRow, 'sessionId'>>
  /** Whether a question in it came with its Slack thread's text. */
  threaded?: boolean
  metadata?: { handedOver: Array<{ from: string; seq: number; filled?: unknown }> }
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
  /** `chat` as a hand-over to `to` leaves it, after `seq` messages. */
  const handedOver = (chat: Chat, to: string, seq = 2): Chat => ({
    ...chat, userId: to, initiator: to, metadata: { handedOver: [...(chat.metadata?.handedOver ?? []), { from: chat.userId, seq }] },
  })
  const member = (principalId: string, principalType = 'user') => ({ principalType, principalId, role: 'viewer' })

  beforeEach(() => {
    chats = []
    projects = []
    holding = sinon.stub().callsFake(async (orgId: string, files: ChatFileRef[]) => {
      const live = chats.filter((c) => c.orgId === orgId && !c.isDeleted)
      return chatsHolding(
        files,
        live.flatMap((c) => [...c.files.map((recordId) => ({ recordId, seq: 1 })), ...(c.rows ?? [])].map((row) => ({ ...row, sessionId: c._id }))),
        live.map((c) => ({ sessionId: c._id, agentKey: c.agentKey, ownerId: c.userId, handedOver: c.metadata?.handedOver })),
      )
    })
    setConversationRepository({
      listOwnedChatsHolding: holding,
      threadTextReached: async (orgId: string, chatId: string) => chats.some((c) => c._id === chatId && c.orgId === orgId && c.threaded === true),
      findLive: async (scope: { kind: string; agentKey?: string }, chatId: string, orgId: string) =>
        chats.find((c) => c._id === chatId && c.orgId === orgId && !c.isDeleted && (scope.kind === 'agent' ? c.agentKey === scope.agentKey : !c.agentKey)) ?? null,
    } as unknown as ConversationRepository)
    setProjectRepository({
      getLive: async (projectId: string) => projects.find((p) => p._id === projectId) ?? null,
      findLiveInOrg: async (projectId: string, orgId: string) => projects.find((p) => p._id === projectId && p.orgId === orgId) ?? null,
    } as unknown as ProjectRepository)
  })
  afterEach(() => {
    sinon.restore()
    setConversationRepository()
    setProjectRepository()
  })

  interface Answer { readable: string[]; undecided: string[] }
  const answerTo = async (
    { reader = CAROL, owner = BOB, teamIds = [] as string[], orgId = ORG as unknown, recordId = 'file-1', conversationId }: {
      reader?: string; owner?: string; teamIds?: string[]; orgId?: unknown; recordId?: string; conversationId?: string
    } = {},
    more: string[] = [],
  ): Promise<Answer> => {
    const guards = new DefaultConversationGuards({ projects: {} } as never)
    let failure: Error | undefined
    let answer: Answer | undefined
    const res = { status: () => res, json: (body: Answer) => ((answer = body), res) }
    const body = { readerId: reader, teamIds, files: [{ recordId, ownerId: owner, ...(conversationId && { conversationId }) }, ...more.map((other) => ({ recordId: other, ownerId: owner }))] }
    await readableChatFiles(guards)({ tokenPayload: { orgId }, body } as never, res as never, ((e: Error) => (failure = e)) as never)
    if (failure) throw failure
    return answer!
  }
  const ask = async (question?: Parameters<typeof answerTo>[0]): Promise<string[]> => (await answerTo(question)).readable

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

  it('a chat with a question that came with its thread opens what is attached there, and nothing made there', async () => {
    const chat = sharedChat({ threaded: true })
    const made = { recordId: 'made-1', conversationId: chat._id }
    chats = [chat]
    expect(await ask({ recordId: 'file-1' })).to.deep.equal(['file-1'])
    expect(await answerTo(made)).to.deep.equal({ readable: [], undecided: [] })
    // Attached to another chat that is shared too, the same file is open there, also where that one has a thread's text.
    const holding = (row: Partial<FileRow>) => sharedChat({ files: [], rows: [{ recordId: 'made-1', seq: 2, ...row }], threaded: true })
    chats = [chat, holding({ author: BOB })]
    expect(await ask(made)).to.deep.equal(['made-1'])
    chats = [chat, holding({})]
    expect(await ask(made), 'nobody named').to.deep.equal([])
    // Only cited there, it is not.
    chats = [chat, holding({ author: BOB, cited: true })]
    expect(await ask(made)).to.deep.equal([])
    chats = [chat, sharedChat({ files: ['made-1'] })]
    expect(await ask(made)).to.deep.equal(['made-1'])
  })

  for (const kind of ['attached', 'made'] as const) {
    describe(`a file ${kind} in the chat`, () => {
      const chatId = id()
      const file = kind === 'attached' ? { recordId: 'file-1' } : { recordId: 'made-1', conversationId: chatId }
      const inChat = (chat: Chat): Chat => ({ ...chat, _id: chatId, files: kind === 'attached' ? ['file-1'] : [] })

      it('closes when its author makes the chat private, though the reader is still in the project', async () => {
        projects = [project([member(CAROL)])]
        chats = [inChat(projectChat())]
        expect(await ask(file)).to.deep.equal([file.recordId])
        chats = [inChat(projectChat({ projectVisibility: 'private' }))]
        expect(await ask(file)).to.deep.equal([])
      })

      it('closes when the reader is taken off the team, though the project keeps the team', async () => {
        projects = [project([member(TEAM, 'team')])]
        chats = [inChat(projectChat())]
        expect(await ask({ ...file, teamIds: [TEAM] })).to.deep.equal([file.recordId])
        expect(await ask({ ...file, teamIds: ['team-2'] })).to.deep.equal([])
      })

      it('stays open to the people of a chat handed over from its owner, and to no one else', async () => {
        const chat = handedOver(inChat(sharedChat()), ANN)
        chats = [chat]
        expect(await ask(file)).to.deep.equal([file.recordId])
        expect(await ask({ ...file, reader: ANN }), 'who has the chat now').to.deep.equal([file.recordId])
        expect(await ask({ ...file, reader: EVE }), 'never in the chat').to.deep.equal([])
        expect(await ask({ ...file, orgId: OTHER_ORG }), 'another org').to.deep.equal([])
        chats = [handedOver(chat, EVE, 4)]
        expect(await ask(file), 'handed over again').to.deep.equal([file.recordId])
        expect(await ask({ ...file, reader: ANN }), 'who no longer has it').to.deep.equal([])
        chats = [{ ...chat, sharedWith: [] }]
        expect(await ask(file), 'taken out of the chat').to.deep.equal([])
        chats = [{ ...chat, isDeleted: true }]
        expect(await ask(file), 'the chat deleted').to.deep.equal([])
      })
    })
  }

  it('what a chat names after it was handed over counts for its new owner alone', async () => {
    // Ann took over Bob's chat and names another file of Bob's in it.
    const chat = handedOver(sharedChat({ files: ['file-1'] }), ANN)
    chats = [{ ...chat, rows: [{ recordId: 'file-2', seq: 3 }, { recordId: 'ann-1', seq: 3 }] }]
    expect(await ask({ recordId: 'file-2' })).to.deep.equal([])
    expect(await ask({ recordId: 'ann-1', owner: ANN })).to.deep.equal(['ann-1'])
    expect(await ask({ recordId: 'file-1', owner: ANN }), 'what the earlier owner sent is not hers').to.deep.equal([])
  })

  it('a hand-over filled in later opens no file of its owner, before and after the chat is handed over again', async () => {
    const chat = handedOver(sharedChat(), ANN)
    chats = [{ ...chat, metadata: { handedOver: [{ from: BOB, seq: 2, filled: true }] } }]
    expect(await ask()).to.deep.equal([])
    expect(await ask({ recordId: 'made-1', conversationId: chat._id })).to.deep.equal([])
    chats = [{ ...handedOver(chats[0]!, EVE, 4), rows: [{ recordId: 'ann-1', seq: 3 }] }]
    expect(await ask()).to.deep.equal([])
    expect(await ask({ recordId: 'ann-1', owner: ANN })).to.deep.equal(['ann-1'])
  })

  it('who a file is noted as put by goes by the same hand-overs, so a later edit opens none either', () => {
    const question = { seq: 1, attachments: [{ recordId: 'file-1' }] }
    const put = (mark: object) => whoPutFiles(question, { ownerId: ANN, handedOver: [{ from: BOB, seq: 2, ...mark }] }).map((f) => f.userId)
    expect(put({})).to.deep.equal([BOB])
    expect(put({ filled: true })).to.deep.equal([ANN])
  })

  it('a message that names its sender speaks for them, whoever has the chat', async () => {
    // Taken over before the chat kept a trace of it.
    chats = [sharedChat({ userId: ANN, initiator: ANN, files: [], rows: [{ recordId: 'file-1', seq: 1, author: BOB }] })]
    expect(await ask()).to.deep.equal(['file-1'])
    chats = [sharedChat({ userId: ANN, initiator: ANN })]
    expect(await ask(), 'no trace and no sender').to.deep.equal([])
    chats = [sharedChat({ files: [], rows: [{ recordId: 'file-1', seq: 1, author: EVE }] })]
    expect(await ask(), "someone else's message in the owner's chat").to.deep.equal([])
  })

  it("a copy of the chat opens the file when the file's owner made it, not when a member did", async () => {
    const cites = [{ recordId: 'file-1', seq: 2 }]
    chats = [sharedChat({ files: [], rows: cites })]
    expect(await ask()).to.deep.equal(['file-1'])
    chats = [sharedChat({ userId: CAROL, initiator: CAROL, sharedWith: [], files: [], rows: cites })]
    expect(await ask()).to.deep.equal([])
  })

  it('a second chat keeps it open, and closes it when that one is unshared too', async () => {
    const first = sharedChat(), second = sharedChat()
    chats = [first, second]
    expect(await ask()).to.deep.equal(['file-1'])
    chats = [{ ...first, sharedWith: [] }, second]
    expect(await ask()).to.deep.equal(['file-1'])
    chats = [{ ...first, sharedWith: [] }, { ...second, sharedWith: [] }]
    expect(await ask()).to.deep.equal([])
  })

  it('past the number of chats it looks at, a file is undecided, never yes or no, and the others are answered', async () => {
    const closed = (count: number) => Array.from({ length: count }, () => sharedChat({ sharedWith: [] }))
    chats = closed(CHATS_PER_FILE_MAX)
    expect(await answerTo()).to.deep.equal({ readable: [], undecided: [] })
    const other = sharedChat({ files: ['file-2'] })
    chats = [...closed(CHATS_PER_FILE_MAX), sharedChat(), other]
    expect(await answerTo({}, ['file-2'])).to.deep.equal({ readable: ['file-2'], undecided: ['file-1'] })
    chats = [sharedChat(), ...closed(CHATS_PER_FILE_MAX)]
    expect(await answerTo()).to.deep.equal({ readable: ['file-1'], undecided: [] })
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
