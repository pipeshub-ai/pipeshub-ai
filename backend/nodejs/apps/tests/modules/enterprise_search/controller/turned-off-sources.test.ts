import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import * as controller from '../../../../src/modules/enterprise_search/controller/es_controller'
import { setProjectRepository, type ProjectRepository } from '../../../../src/libs/repositories/project'
import { ForbiddenError } from '../../../../src/libs/errors/http.errors'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { ProjectService } from '../../../../src/modules/projects/services/project.service'
import { ProjectsFeature } from '../../../../src/modules/projects/utils/projects-feature'
import { behindGuard, realGuards } from '../helpers/guarded-chat'
import { turnDeps } from '../helpers/turn-deps'
import { FakeAIBackend, FakeSSEResponse, InMemoryChatStore, oid, settle } from './chat-test-harness'
import { appConfig, asOwnerRequest, requestFor, seedConversation, type StreamHandler } from './streaming-flows'

/**
 * `noSources` on every chat route: a project question with every source turned off searches the project's own files
 * only, nothing when the project can't be loaded, and it stays off once the chat has left the project.
 */

const PROJECT = oid()
const SOURCE = '11111111-1111-4111-8111-111111111111'
const OWN_FILES = '22222222-2222-4222-8222-222222222222'
const NONE = { apps: [], kb: [] }

type Route = { name: string; first?: true; regenerate?: true; handler: () => StreamHandler }
const routes: Route[] = [
  { name: 'first send, streamed', first: true, handler: () => controller.streamChat(appConfig, turnDeps()) as StreamHandler },
  { name: 'first send', first: true, handler: () => controller.createConversation(appConfig, turnDeps()) as unknown as StreamHandler },
  { name: 'follow-up, streamed', handler: () => behindGuard(realGuards(), 'send', controller.addMessageStream(appConfig, turnDeps()) as StreamHandler) as StreamHandler },
  { name: 'follow-up', handler: () => behindGuard(realGuards(), 'send', controller.addMessage(appConfig, turnDeps()) as unknown as StreamHandler) as StreamHandler },
  { name: 'regenerate', regenerate: true, handler: () => behindGuard(realGuards(), 'regenerate', controller.regenerateAnswers(appConfig, turnDeps()) as StreamHandler) as StreamHandler },
]

interface Asked {
  filters: Record<string, unknown>
  strictScope?: boolean
  /** The scope the question is stored with. */
  stored?: object
}

interface Chat {
  inProject: boolean
  /** The project can't be loaded for this turn. */
  notLoaded?: true
  /** The person was removed from the project since. */
  removed?: true
  /** The question says it was asked in a project: in the request or, answered again, as stored. */
  narrowed?: boolean
}

/** Asks once, in a new store. */
async function ask(route: Route, chat: Chat, body: Record<string, unknown>): Promise<Asked> {
  sinon.restore()
  sinon.stub(ProjectsFeature, 'isEnabled').resolves(chat.notLoaded !== true)
  const access = sinon.stub(ProjectService, 'assertAccess')
  if (chat.removed) access.rejects(new ForbiddenError('no access'))
  else access.resolves({
    role: 'owner',
    project: { _id: PROJECT, chatSharing: 'private', knowledgeScope: { apps: [], kb: [SOURCE] }, linkedKnowledgeBaseId: OWN_FILES, tools: [] },
  } as never)
  sinon.stub(ProjectService, 'touchActivity').resolves()
  // Read by the route's guard, in one of these two ways: the chat's owner needs nothing from it.
  const none = () => Promise.resolve(null)
  setProjectRepository({ getLive: none, findLiveInOrg: none, isLiveWithoutTeamMembers: () => Promise.resolve(false) } as unknown as ProjectRepository)
  const store = new InMemoryChatStore({ copies: true })
  const ai = new FakeAIBackend()
  store.install()
  ai.install()
  ai.reply(/\/chat(\/stream)?$/, 200, { answer: 'ok', citations: [], confidence: 'High' })
  const params: Record<string, string> = {}
  const sent: Record<string, unknown> = { ...body }
  const marked = chat.narrowed === undefined ? undefined : { ...NONE, narrowed: chat.narrowed }
  if (!route.regenerate) sent.query = 'And the one before?'
  if (!route.regenerate && marked) sent.appliedFilters = marked
  if (route.first) {
    if (chat.inProject) sent.projectId = String(PROJECT)
  } else {
    const { session, botId } = seedConversation(store, false)
    if (chat.inProject) session.set({ projectId: PROJECT })
    if (route.regenerate && marked) store.messages.find((m) => m.messageType === 'user_query')!.set({ appliedFilters: marked })
    params.conversationId = String(session._id)
    if (route.regenerate) params.messageId = botId
  }
  const next = sinon.stub()
  const done = asOwnerRequest(() => route.handler()(requestFor({ params, body: sent }) as never, new FakeSSEResponse() as never, next as never))
  await settle()
  void done
  expect(next.firstCall?.args[0], 'no error').to.equal(undefined)
  const call = ai.calls.find(({ url }) => /\/chat(\/stream)?$/.test(url))
  expect(call, 'the AI service was asked').to.not.equal(undefined)
  const stored = store.messages.filter((m) => m.messageType === 'user_query').at(-1)?.toObject().appliedFilters
  return { ...(call!.body as unknown as Asked), stored }
}

describe('a question asked with every project source turned off', () => {
  beforeEach(() => registerAppUpstreams(appConfig))
  afterEach(() => {
    registerUpstreams({})
    setProjectRepository()
    sinon.restore()
  })

  for (const route of routes) {
    describe(route.name, () => {
      it("in a project searches the project's own files only, and the whole project without the flag", async () => {
        const off = await ask(route, { inProject: true }, { filters: NONE, noSources: true })
        expect(off.filters).to.deep.include({ apps: [], kb: [OWN_FILES] })
        const whole = await ask(route, { inProject: true }, { filters: NONE })
        expect(whole.filters.kb).to.have.members([SOURCE, OWN_FILES])
        if (!route.regenerate) {
          expect(off.stored).to.deep.include({ narrowed: true })
          expect(whole.stored).to.deep.include({ narrowed: false })
        }
      })

      if (!route.first) {
        it('in a project that is not loaded searches nothing', async () => {
          const off = await ask(route, { inProject: true, notLoaded: true }, { filters: NONE, noSources: true })
          expect(off.strictScope).to.equal(true)
          const unsaid = await ask(route, { inProject: true, notLoaded: true }, { noSources: true })
          expect(unsaid.filters).to.deep.include({ apps: [], kb: [] })
        })

        it('in a project the person was removed from searches nothing, in this question and once the chat has left it', async () => {
          for (const inProject of [true, false]) {
            const off = await ask(route, { inProject, removed: true, narrowed: true }, { filters: NONE, noSources: true })
            expect(off.strictScope, String(inProject)).to.equal(true)
          }
        })
      }

      it('stays off for a question from a project the chat has left, and is ignored for any other', async () => {
        const left = await ask(route, { inProject: false, narrowed: true }, { filters: NONE, noSources: true })
        expect(left.strictScope).to.equal(true)
        const never = await ask(route, { inProject: false }, { filters: NONE, noSources: true })
        expect(never.strictScope).to.equal(undefined)
      })
    })
  }
})
