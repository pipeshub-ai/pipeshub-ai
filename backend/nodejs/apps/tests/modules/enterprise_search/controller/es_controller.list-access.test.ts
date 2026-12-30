import 'reflect-metadata'
import { schemaExtensions } from '../../../../src/edition-schemas'
import { expect } from 'chai'
import sinon from 'sinon'
import { Types } from 'mongoose'
import * as controller from '../../../../src/modules/enterprise_search/controller/es_controller'
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema'
import { ChatSessionMessage } from '../../../../src/modules/enterprise_search/schema/chat.session.message.schema'
import { Project } from '../../../../src/modules/projects/schema/project.schema'
import { ProjectsFeature } from '../../../../src/modules/projects/utils/projects-feature'
import {
  addComputedFields,
  buildFilter,
} from '../../../../src/modules/enterprise_search/utils/utils'
import * as searchUtils from '../../../../src/modules/enterprise_search/utils/utils'
import { EXCLUDE_AGENT, ONLY_AGENT } from '../../../../src/modules/enterprise_search/constants/constants'
import { FakeAIBackend, FakeSSEResponse, holdMetadataAs, InMemoryChatStore, METADATA_FORMS, oid, settle, textOf } from './chat-test-harness'
import { inRequestOrg } from '../../../helpers/request-org-context'
import { agentArchivesScope, agentListScope, chatArchivesScope, chatListScope, ListScopeEnv, withListScope } from '../helpers/list-scope'

const ORG = oid()
const OWNER = oid()
const READER = oid()
const PMEMBER = oid()
const STRANGER = oid()
const TEAM_USER = oid()
const PROJECT = oid()
const TEAM = 'team-1'
const AGENT_KEY = 'agent-1'
const appConfig = { aiBackend: 'http://ai.test', jwtSecret: 'x', scopedJwtSecret: 'y' } as never

type JsonHandler = (req: never, res: never, next: never) => Promise<unknown>
type Row = Record<string, unknown> & { _id: unknown; title: string; isOwner: boolean; accessLevel: string; access?: Record<string, unknown> }
type Filter = Record<string, unknown>

// eslint-disable-next-line @typescript-eslint/no-unnecessary-type-parameters -- callers name the body's type
async function call<T = Record<string, unknown>>(
  handler: JsonHandler,
  user: Types.ObjectId,
  { params = {}, query = {} }: { params?: Record<string, string>; query?: Record<string, string> } = {},
): Promise<{ body: T; error?: Error & { statusCode?: number } }> {
  const res = new FakeSSEResponse()
  const next = sinon.stub()
  const req = { headers: {}, params, query, body: {}, user: { userId: String(user), orgId: String(ORG) }, context: { requestId: 'req-list' } }
  await handler(req as never, res as never, next as never)
  await settle()
  return { body: res.jsonBody as T, error: next.firstCall?.args[0] as never }
}

const titles = (rows: Array<{ title: string }>): string[] => rows.map((r) => r.title).sort()

function seedWorld(): InMemoryChatStore {
  const store = new InMemoryChatStore()
  store.install()
  new FakeAIBackend().install()
  for (const agent of [false, true]) {
    const kind = agent ? { sessionType: 'agent', agentKey: AGENT_KEY } : {}
    const tag = agent ? 'agent ' : ''
    const base = { orgId: ORG, userId: OWNER, initiator: OWNER, ...kind }
    const shared = { isShared: true, sharedWith: [{ userId: READER, accessLevel: 'read' }] }
    const inProject = { projectId: PROJECT, projectVisibility: 'project' }
    const archived = { isArchived: true, archivedBy: OWNER }
    store.addSession({ ...base, title: `${tag}own` })
    store.addSession({ ...base, ...shared, title: `${tag}shared` })
    store.addSession({ ...base, ...inProject, title: `${tag}project` })
    store.addSession({ ...base, ...archived, title: `${tag}archived own` })
    store.addSession({ ...base, ...archived, ...shared, title: `${tag}archived shared` })
    store.addSession({ ...base, ...archived, ...inProject, title: `${tag}archived project` })
  }
  return store
}

const ACTORS = [
  { name: 'owner', id: OWNER },
  { name: 'shared reader', id: READER },
  { name: 'project member', id: PMEMBER },
  { name: 'stranger', id: STRANGER },
]
const DEFAULT_SCOPE: ListScopeEnv = { projectIds: [String(PROJECT)] }

const without = (row: Record<string, unknown>, ...keys: string[]): Record<string, unknown> => {
  const copy = { ...row }
  for (const key of keys) delete copy[key]
  return copy
}

/** What the replaced filters returned for this caller, shaped as the replaced handlers shaped it. */
async function legacy(filter: Filter, userId: Types.ObjectId, stripShared: boolean): Promise<Row[]> {
  const docs = (await ChatSession.find(filter as never).lean().exec()) as unknown as Array<Record<string, unknown>>
  return docs.map((doc) => {
    // Who a chat was shared with is the owner's business, on every list row a non-owner sees.
    const notOwner = String(doc.initiator) !== String(userId)
    const row = without(
      doc,
      '__v',
      ...schemaExtensions.editionSessionFields,
      ...(stripShared || notOwner ? ['sharedWith'] : []),
    )
    return addComputedFields(row as never, String(userId)) as unknown as Row
  })
}

/** The removed `buildAgentConversationFilter` / `buildAgentSharedWithMeFilter`, with no query params: the default oracle. */
const legacyAgentOwn = (orgId: string, userId: string, agentKey: string, projectIds: Types.ObjectId[] = []): Filter => ({
  ...ONLY_AGENT,
  agentKey,
  orgId: new Types.ObjectId(orgId),
  isDeleted: false,
  $or: [
    { userId: new Types.ObjectId(userId) },
    ...(projectIds.length > 0 ? [{ projectId: { $in: projectIds }, projectVisibility: 'project' }] : []),
  ],
})
const legacyAgentSharedWithMe = (orgId: string, userId: string, agentKey: string): Filter => ({
  ...ONLY_AGENT,
  agentKey,
  orgId: new Types.ObjectId(orgId),
  isDeleted: false,
  isShared: true,
  'sharedWith.userId': userId,
})

const shapeOf = (row: Row, withKeys: boolean): Record<string, unknown> => ({
  ...(withKeys && { keys: Object.keys(row).filter((k) => k !== 'sharedBy' && k !== 'id').sort() }),
  isOwner: row.isOwner,
  accessLevel: row.accessLevel,
})

describe('es_controller list surfaces', () => {
  let projectsEnabled: sinon.SinonStub
  beforeEach(() => {
    projectsEnabled = sinon.stub(ProjectsFeature, 'isEnabled').resolves(true)
  })

  afterEach(() => {
    sinon.restore()
  })

  describe('default: same ids and row shape as the filters they replaced', () => {
    const req = (userId: Types.ObjectId, query: Record<string, string> = {}): never =>
      ({ query, params: { agentKey: AGENT_KEY }, user: { userId: String(userId), orgId: String(ORG) } }) as never
    const archived = { isArchived: true, archivedBy: { $exists: true } }
    const projects = [PROJECT]

    // The archive handlers reshape rows themselves (messages, archivedAt); only the access fields are compared there.
    const expectSame = (actual: Row[], expected: Row[], withKeys = true): void => {
      expect(titles(actual)).to.deep.equal(titles(expected))
      const byTitle = (rows: Row[]) => Object.fromEntries(rows.map((r) => [r.title, shapeOf(r, withKeys)]))
      expect(byTitle(actual)).to.deep.equal(byTitle(expected))
    }

    for (const actor of ACTORS) {
      describe(actor.name, () => {
        const org = String(ORG)
        const user = String(actor.id)

        it('GET / source=owned', async () => {
          seedWorld()
          const handler = withListScope(controller.getAllConversations as JsonHandler, 'chat', chatListScope, DEFAULT_SCOPE)
          const out = await call<{ conversations: Row[] }>(handler, actor.id)
          const filter = { ...buildFilter(req(actor.id), org, user, undefined, true, false), ...EXCLUDE_AGENT }
          expectSame(out.body.conversations, await legacy(filter, actor.id, false))
        })

        it('GET / source=shared', async () => {
          seedWorld()
          const handler = withListScope(controller.getAllConversations as JsonHandler, 'chat', chatListScope, DEFAULT_SCOPE)
          const out = await call<{ conversations: Row[] }>(handler, actor.id, { query: { source: 'shared' } })
          // The shared list leaves the chats of a project the caller can open to that project's own list.
          const filter = { ...buildFilter(req(actor.id), org, user, undefined, false, true), ...EXCLUDE_AGENT, projectId: { $nin: projects } }
          expectSame(out.body.conversations, await legacy(filter, actor.id, true))
        })

        it('GET /show/archives', async () => {
          seedWorld()
          const handler = withListScope(controller.listAllArchivesConversation(appConfig) as JsonHandler, 'chat', chatArchivesScope, DEFAULT_SCOPE)
          const out = await call<{ conversations: Row[] }>(handler, actor.id)
          const filter = { ...buildFilter(req(actor.id), org, user), ...archived, ...EXCLUDE_AGENT }
          expectSame(out.body.conversations, await legacy(filter, actor.id, false), false)
        })

        it('GET /:agentKey/conversations, own and shared-with-me', async () => {
          seedWorld()
          const handler = withListScope(controller.getAllAgentConversations as JsonHandler, 'agent', agentListScope, DEFAULT_SCOPE)
          const out = await call<{ conversations: Row[]; sharedWithMeConversations: Row[] }>(handler, actor.id, { params: { agentKey: AGENT_KEY } })
          const main = { ...legacyAgentOwn(org, user, AGENT_KEY, projects), isArchived: { $ne: true } }
          const sharedWithMe = { ...legacyAgentSharedWithMe(org, user, AGENT_KEY), isArchived: { $ne: true } }
          expectSame(out.body.conversations, await legacy(main, actor.id, false))
          expectSame(out.body.sharedWithMeConversations, await legacy(sharedWithMe, actor.id, true))
        })

        it('GET /:agentKey/conversations/show/archives', async () => {
          seedWorld()
          const handler = withListScope(controller.listAllArchivesAgentConversation() as JsonHandler, 'agent', agentArchivesScope, DEFAULT_SCOPE)
          const out = await call<{ conversations: Row[] }>(handler, actor.id, { params: { agentKey: AGENT_KEY } })
          const filter = { ...legacyAgentOwn(org, user, AGENT_KEY), ...archived }
          expectSame(out.body.conversations, await legacy(filter, actor.id, false), false)
        })

        it('GET /show/archives/search matches archived chats by title, plus own archived agent chats', async () => {
          seedWorld()
          sinon.stub(ChatSessionMessage, 'aggregate').resolves([])
          sinon.stub(ChatSession, 'aggregate').callsFake((async ([stage]: [{ $match: Filter }]) =>
            ChatSession.find(stage.$match as never).lean().exec()) as never)
          const handler = withListScope(
            controller.searchArchivedConversations(appConfig) as JsonHandler,
            'chat',
            chatArchivesScope,
            DEFAULT_SCOPE,
          )
          const out = await call<{ conversations: Row[] }>(handler, actor.id, { query: { search: 'archived' } })
          const assistant = { ...buildFilter(req(actor.id), org, user), ...archived, ...EXCLUDE_AGENT }
          const expected = [
            ...(await legacy(assistant, actor.id, false)),
            ...(await legacy({ ...legacyAgentOwn(org, user, AGENT_KEY), ...archived }, actor.id, false)).filter(
              (r) => r.isOwner,
            ),
          ].filter((r) => /archived/.test(r.title))
          expect(titles(out.body.conversations)).to.deep.equal(titles(expected))
        })
      })
    }
  })

  describe("the shared list leaves a project's chats to the project", () => {
    const seed = (): void => {
      const store = seedWorld()
      // A project chat also shared to one person directly is still the project's.
      store.addSession({
        orgId: ORG, userId: OWNER, initiator: OWNER, title: 'project shared',
        projectId: PROJECT, projectVisibility: 'project', isShared: true, sharedWith: [{ userId: READER, accessLevel: 'read' }],
      })
    }
    const list = withListScope(controller.getAllConversations as JsonHandler, 'chat', chatListScope, DEFAULT_SCOPE)

    it('a project member and a direct reader get no project chat in source=shared', async () => {
      seed()
      const member = await call<{ conversations: Row[] }>(list, PMEMBER, { query: { source: 'shared' } })
      expect(titles(member.body.conversations)).to.deep.equal([])
      const reader = await call<{ conversations: Row[] }>(list, READER, { query: { source: 'shared' } })
      expect(titles(reader.body.conversations)).to.deep.equal(['shared'])
    })

    it('a direct reader who cannot open the project gets the chat shared with them, and nothing else of the project', async () => {
      seed()
      const outsider = withListScope(controller.getAllConversations as JsonHandler, 'chat', chatListScope, { projectIds: [] })
      const reader = await call<{ conversations: Row[] }>(outsider, READER, { query: { source: 'shared' } })
      expect(titles(reader.body.conversations)).to.deep.equal(['project shared', 'shared'])
      expect((await call<{ conversations: Row[] }>(outsider, PMEMBER, { query: { source: 'shared' } })).body.conversations).to.deep.equal([])
    })

    it('with Projects off nothing is left out, as the project has no list to show them', async () => {
      seed()
      projectsEnabled.resolves(false)
      const reader = await call<{ conversations: Row[] }>(list, READER, { query: { source: 'shared' } })
      expect(titles(reader.body.conversations)).to.include.members(['project shared', 'shared'])
      const member = await call<{ conversations: Row[] }>(list, PMEMBER, { query: { source: 'shared' } })
      expect(titles(member.body.conversations)).to.deep.equal(['project', 'project shared'])
    })

    it('the list of the project still has them', async () => {
      seed()
      const member = await call<{ conversations: Row[] }>(list, PMEMBER, { query: { source: 'shared', projectId: String(PROJECT) } })
      expect(titles(member.body.conversations)).to.deep.equal(['project', 'project shared'])
    })

    it('a search still finds them', async () => {
      seed()
      sinon.stub(ChatSessionMessage, 'aggregate').resolves([])
      const member = await call<{ conversations: Row[] }>(list, PMEMBER, { query: { source: 'shared', search: 'project' } })
      expect(titles(member.body.conversations)).to.deep.equal(['project', 'project shared'])
    })
  })

  for (const form of METADATA_FORMS) it(`no list tells anyone whose chat it was before a hand-over, and other metadata stays (${form})`, async () => {
    const EARLIER = String(oid())
    const metadata = { forkedFromConversationId: 'source-1', handedOver: [{ from: EARLIER, seq: 3 }] }
    const seed = (): void => {
      const store = seedWorld()
      sinon.stub(ChatSessionMessage, 'aggregate').resolves([])
      sinon.stub(ChatSession, 'aggregate').callsFake((async ([stage]: [{ $match: Filter }]) =>
        ChatSession.find(stage.$match as never).lean().exec()) as never)
      const shared = { orgId: ORG, userId: OWNER, initiator: OWNER, isShared: true, sharedWith: [{ userId: READER, accessLevel: 'read' }], metadata }
      for (const chat of [
        { title: 'archived handed over', isArchived: true, archivedBy: OWNER },
        { title: 'handed over' },
        { title: 'agent handed over', sessionType: 'agent', agentKey: AGENT_KEY },
      ]) holdMetadataAs(store.addSession({ ...shared, ...chat }), form)
    }
    const routes: Array<[JsonHandler, Parameters<typeof withListScope>[1], Parameters<typeof withListScope>[2], Parameters<typeof call>[2]]> = [
      [controller.getAllConversations as JsonHandler, 'chat', chatListScope, { query: { source: 'owned' } }],
      [controller.getAllConversations as JsonHandler, 'chat', chatListScope, { query: { source: 'shared' } }],
      [controller.listAllArchivesConversation(appConfig) as JsonHandler, 'chat', chatArchivesScope, {}],
      [controller.searchArchivedConversations(appConfig) as JsonHandler, 'chat', chatArchivesScope, { query: { search: 'archived' } }],
      [controller.getAllAgentConversations as JsonHandler, 'agent', agentListScope, { params: { agentKey: AGENT_KEY } }],
    ]
    for (const [at, [handler, kind, scope, request]] of routes.entries()) {
      let shown = 0
      for (const user of [OWNER, READER]) {
        seed()
        const wire = textOf((await call(withListScope(handler, kind, scope, DEFAULT_SCOPE), user, request)).body)
        expect(wire).to.not.include(EARLIER)
        expect(wire).to.not.include('handedOver"')
        if (wire.includes('source-1')) shown += 1
        sinon.restore()
        sinon.stub(ProjectsFeature, 'isEnabled').resolves(true)
      }
      expect(shown, `route ${String(at)} lists the chat with its other metadata`).to.be.greaterThan(0)
    }
  })

  describe("an archive row of a chat the caller does not own carries no sharedWith", () => {
    const archivedSharedRow = async (route: 'archives' | 'search', user: Types.ObjectId): Promise<Row> => {
      seedWorld()
      sinon.stub(ChatSessionMessage, 'aggregate').resolves([])
      sinon.stub(ChatSession, 'aggregate').callsFake((async ([stage]: [{ $match: Filter }]) =>
        ChatSession.find(stage.$match as never).lean().exec()) as never)
      const handler = withListScope(
        (route === 'archives'
          ? controller.listAllArchivesConversation(appConfig)
          : controller.searchArchivedConversations(appConfig)) as JsonHandler,
        'chat',
        chatArchivesScope,
        DEFAULT_SCOPE,
      )
      const out = await call<{ conversations: Row[] }>(handler, user, route === 'search' ? { query: { search: 'archived' } } : {})
      const row = out.body.conversations.find((r) => r.title === 'archived shared')
      expect(row, 'the archived shared chat is listed for this caller').to.not.equal(undefined)
      return row as Row
    }

    it('a recipient who may write still reads their own access level', async () => {
      const store = seedWorld()
      store.addSession({
        orgId: ORG, userId: OWNER, initiator: OWNER, title: 'archived writable', isArchived: true, archivedBy: OWNER,
        isShared: true, sharedWith: [{ userId: READER, accessLevel: 'write' }],
      })
      const handler = withListScope(controller.listAllArchivesConversation(appConfig) as JsonHandler, 'chat', chatArchivesScope, DEFAULT_SCOPE)
      const out = await call<{ conversations: Row[] }>(handler, READER)
      const row = out.body.conversations.find((r) => r.title === 'archived writable')
      expect(row?.accessLevel).to.equal('write')
      expect(row?.sharedWith).to.equal(undefined)
    })

    for (const route of ['archives', 'search'] as const) {
      it(`${route}: a recipient is not told who else reads it`, async () => {
        expect((await archivedSharedRow(route, READER)).sharedWith).to.equal(undefined)
      })

      it(`${route}: the owner's row still has it`, async () => {
        expect((await archivedSharedRow(route, OWNER)).sharedWith).to.have.length(1)
      })
    }
  })

  describe('team access to a project does not reach its chats, on detail or in lists', () => {
    {
      it(`a project team member does not list the project-visible chat`, async () => {
        seedWorld()
        sinon.stub(Project, 'find').returns({
          lean: () =>
            Promise.resolve([
              { _id: PROJECT, orgId: ORG, userId: oid(), visibility: 'private', members: [{ principalType: 'team', teamId: TEAM, principalId: TEAM, role: 'viewer' }] },
            ]),
        } as never)
        const env: ListScopeEnv = {
          projectIdsFor: ({ teamIds }) => (Array.isArray(teamIds) && teamIds.includes(TEAM) ? [String(PROJECT)] : []),
        }
        const handler = withListScope(controller.getAllConversations as JsonHandler, 'chat', chatListScope, env)
        const member = await call<{ conversations: Row[] }>(handler, TEAM_USER, { query: { source: 'shared' } })
        expect(member.body.conversations).to.deep.equal([])
      })
    }
  })

  describe('filters stay separate $and members', () => {
    it('a search narrows each access branch instead of replacing it', async () => {
      const store = seedWorld()
      store.addSession({ orgId: ORG, userId: STRANGER, initiator: STRANGER, title: 'own but not mine' })
      sinon.stub(ChatSessionMessage, 'aggregate').resolves([])
      const handler = withListScope(controller.getAllConversations as JsonHandler, 'chat', chatListScope, DEFAULT_SCOPE)

      const out = await call<{ conversations: Row[] }>(handler, OWNER, { query: { search: 'own' } })

      expect(titles(out.body.conversations)).to.deep.equal(['own'])
      const filter = (ChatSession.countDocuments as sinon.SinonStub).lastCall.args[0] as { $or: Array<{ $and: Filter[] }> }
      // The access `$or` is the top-level `$or`, so the index serves each branch in list order.
      expect(Object.keys(filter)).to.deep.equal(['$or'])
      for (const branch of filter.$or) {
        expect(branch.$and).to.deep.include({ isArchived: false, sessionType: 'chat', compareOf: { $exists: false } })
        expect(branch.$and.at(-1)).to.have.property('$or')
      }
    })

    it('rows of other users that match the search are not listed', async () => {
      seedWorld()
      const handler = withListScope(controller.getAllConversations as JsonHandler, 'chat', chatListScope, DEFAULT_SCOPE)
      sinon.stub(ChatSessionMessage, 'aggregate').resolves([])
      const out = await call<{ conversations: Row[] }>(handler, STRANGER, { query: { search: 'own' } })
      expect(out.body.conversations).to.deep.equal([])
    })
  })

  describe('content search is pushed down to the accessible sessions', () => {
    it('finds the one accessible match among more matches of other users than the search keeps', async () => {
      // The search keeps 10 000 sessions; a smaller cap proves the same without building 10 000 of them.
      const cap = 10
      const findMatches = searchUtils.findSessionIdsMatchingContent
      sinon
        .stub(searchUtils, 'findSessionIdsMatchingContent')
        .callsFake((orgId, search, options) => findMatches(orgId, search, { ...options, limit: cap }))
      const store = new InMemoryChatStore()
      store.install()
      new FakeAIBackend().install()
      const others = Array.from({ length: cap + 1 }, () =>
        store.addSession({ orgId: ORG, userId: STRANGER, initiator: STRANGER, title: 'unrelated' }),
      )
      const mine = store.addSession({ orgId: ORG, userId: OWNER, initiator: OWNER, title: 'my notes' })
      const matching = [...others, mine].map((s) => ({ sessionId: s._id, content: 'needle in here' }))
      // Groups come back in insertion order and are capped, as in the real pipeline.
      sinon.stub(ChatSessionMessage, 'aggregate').callsFake((async ([{ $match }, , { $limit }]: [Record<string, any>, unknown, Record<string, any>]) => {
        const allowed = $match.sessionId ? new Set($match.sessionId.$in.map(String)) : undefined
        return matching
          .filter((m) => !allowed || allowed.has(String(m.sessionId)))
          .slice(0, $limit)
          .map((m) => ({ _id: m.sessionId }))
      }) as never)
      const handler = withListScope(controller.getAllConversations as JsonHandler, 'chat', chatListScope, DEFAULT_SCOPE)

      const out = await call<{ conversations: Row[] }>(handler, OWNER, { query: { search: 'needle' } })

      expect(out.body.conversations.map((c) => c.title)).to.deep.equal(['my notes'])
    })

    it('lists and counts a chat whose answer alone holds the words only while its page shows that answer', async () => {
      const store = new InMemoryChatStore()
      store.install()
      new FakeAIBackend().install()
      const question = { messageType: 'user_query', content: 'What is the code?' }
      const answer = { messageType: 'bot_response', content: 'It is needle.' }
      const steps = Array.from({ length: 12 }, () => ({ messageType: 'tool_call', content: 'step', tools: [] }))
      const chats: Record<string, Array<Record<string, unknown>>> = {
        open: [{ ...question, authorUserId: OWNER }, { ...answer, requestedBy: OWNER }],
        'open, naming no one': [question, answer],
        'open, with no question': [answer],
        'open, long after its question': [question, ...steps, answer],
        closed: [{ ...question, authorUserId: OWNER, appliedFilters: { apps: [], kb: [{ name: 'Restricted source', redacted: true }] } }, { ...answer, requestedBy: OWNER }],
      }
      for (const [title, rows] of Object.entries(chats)) {
        const chat = store.addSession({ orgId: ORG, userId: OWNER, initiator: OWNER, title })
        for (const row of rows) store.addMessage(chat, row)
      }
      sinon.stub(ChatSessionMessage, 'aggregate').resolves([])
      // Behind the auth middleware, in the caller's org.
      const list = withListScope(controller.getAllConversations as JsonHandler, 'chat', chatListScope, DEFAULT_SCOPE)
      const handler = inRequestOrg(list as (req: any, res: any, next: any) => Promise<unknown>)

      const { body } = await call<{ conversations: Row[]; pagination: { totalCount: number } }>(handler, OWNER, { query: { search: 'needle' } })

      expect(titles(body.conversations)).to.deep.equal(Object.keys(chats).filter((title) => title !== 'closed').sort())
      expect(body.pagination.totalCount).to.equal(4)
    })
  })


})
