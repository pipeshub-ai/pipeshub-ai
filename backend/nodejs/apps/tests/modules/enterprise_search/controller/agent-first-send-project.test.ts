import { turnDeps } from '../helpers/turn-deps'
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import * as controller from '../../../../src/modules/enterprise_search/controller/es_controller'
import { ForbiddenError } from '../../../../src/libs/errors/http.errors'
import { ProjectService } from '../../../../src/modules/projects/services/project.service'
import { ProjectsFeature } from '../../../../src/modules/projects/utils/projects-feature'
import { AGENT_CHAT_NOT_IN_PROJECT_MESSAGE } from '../../../../src/modules/enterprise_search/utils/project-context'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { FakeAIBackend, FakeSSEResponse, InMemoryChatStore, oid, settle } from './chat-test-harness'
import { AGENT_KEY, appConfig, asOwnerRequest, requestFor } from './streaming-flows'

/**
 * An agent's first send can't start its chat in a project: the streaming and the non-streaming create routes refuse a
 * `projectId` (403) before any chat is stored, so the agent never answers inside a project. The assistant's first send
 * with the same project lands in it, which shows the request really names a project the caller can use.
 */

type Handler = (req: never, res: never, next: never) => Promise<unknown>

const PROJECT = oid()

interface Sent {
  store: InMemoryChatStore
  ai: FakeAIBackend
  res: FakeSSEResponse
  error: unknown
}

async function send(handler: Handler, params: Record<string, string>, body: Record<string, unknown>): Promise<Sent> {
  const store = new InMemoryChatStore({ copies: true })
  const ai = new FakeAIBackend()
  store.install()
  ai.install()
  ai.reply(/\/chat(\/stream)?$/, 200, { answer: 'ok', citations: [], confidence: 'High' })
  const res = new FakeSSEResponse()
  const next = sinon.stub()
  await asOwnerRequest(() => handler(requestFor({ params, body }) as never, res as never, next as never))
  await settle()
  return { store, ai, res, error: next.firstCall?.args[0] }
}

describe("an agent's first send with a project", () => {
  let assertAccess: sinon.SinonStub

  beforeEach(() => registerAppUpstreams(appConfig))
  afterEach(() => registerUpstreams({}))

  beforeEach(() => {
    sinon.stub(ProjectsFeature, 'isEnabled').resolves(true)
    assertAccess = sinon.stub(ProjectService, 'assertAccess').resolves({
      role: 'owner',
      project: { _id: PROJECT, chatSharing: 'private', knowledgeScope: {}, tools: [] },
    } as never)
    sinon.stub(ProjectService, 'touchActivity').resolves()
  })
  afterEach(() => sinon.restore())

  const routes: Array<{ name: string; handler: () => Handler }> = [
    { name: 'streaming', handler: () => controller.streamAgentConversation(appConfig, turnDeps()) as Handler },
    { name: 'non-streaming', handler: () => controller.createAgentConversation(appConfig, turnDeps()) as Handler },
  ]

  for (const route of routes) {
    it(`is refused on the ${route.name} route, and no chat is stored or asked`, async () => {
      const body = { query: 'Summarise the roadmap', projectId: String(PROJECT) }
      const sent = await send(route.handler(), { agentKey: AGENT_KEY }, body)

      expect(sent.error, 'the request reached the refusal').to.be.instanceOf(ForbiddenError)
      expect((sent.error as ForbiddenError).message).to.equal(AGENT_CHAT_NOT_IN_PROJECT_MESSAGE)
      expect(sent.store.sessions).to.have.length(0)
      expect(sent.ai.calls).to.have.length(0)
      expect(assertAccess.called).to.equal(false)
    })

    it(`starts the agent's chat outside any project on the ${route.name} route when no project is named`, async () => {
      const sent = await send(route.handler(), { agentKey: AGENT_KEY }, { query: 'Summarise the roadmap' })

      expect(sent.error).to.equal(undefined)
      expect(sent.store.sessions).to.have.length(1)
      expect(sent.store.sessions[0]!.projectId).to.equal(undefined)
    })
  }

  it("puts the assistant's first send with the same project in it", async () => {
    const sent = await send(
      controller.createConversation(appConfig, turnDeps()) as Handler,
      {},
      { query: 'Summarise the roadmap', projectId: String(PROJECT) },
    )

    expect(sent.error).to.equal(undefined)
    expect(assertAccess.calledOnce).to.equal(true)
    expect(sent.store.sessions).to.have.length(1)
    expect(String(sent.store.sessions[0]!.projectId)).to.equal(String(PROJECT))
  })
})
