import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import mongoose from 'mongoose'
import * as controller from '../../../../src/modules/enterprise_search/controller/es_controller'
import { HttpError } from '../../../../src/libs/errors/http.errors'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { turnDeps } from '../helpers/turn-deps'
import { FakeAIBackend, FakeSSEResponse, InMemoryChatStore, settle } from './chat-test-harness'
import { AGENT_KEY, ORG, OWNER, appConfig } from './streaming-flows'
import { markScheduledTurn } from '../../../../src/modules/agent-harness/transport/scheduled-turn-mark'

/**
 * A first send under an agent the caller cannot run (or that does not exist) stores nothing.
 * The agent authority answers "no access" and "no such agent" alike (null), so both are the same 404.
 */
type Handler = (req: never, res: never, next: never) => Promise<unknown>

const routes: Array<{ name: string; make: (deps: ReturnType<typeof turnDeps>) => Handler; status: number }> = [
  { name: 'streamAgentConversation', make: (d) => controller.streamAgentConversation(appConfig, d) as Handler, status: 200 },
  { name: 'createAgentConversation', make: (d) => controller.createAgentConversation(appConfig, d) as Handler, status: 201 },
]

describe('agent first send checks the agent before it stores anything ', () => {
  beforeEach(() => registerAppUpstreams(appConfig))
  afterEach(() => {
    registerUpstreams({})
    sinon.restore()
    delete (mongoose.connection as unknown as { readyState?: number }).readyState
  })

  for (const route of routes) {
    describe(route.name, () => {
      const send = async (
        authorizeRun: sinon.SinonStub,
        headers: Record<string, string> = { authorization: 'Bearer user-token' },
        scheduled: false | 'unchecked' | 'checked' = false,
      ) => {
        const store = new InMemoryChatStore()
        const ai = new FakeAIBackend()
        store.install()
        ai.install()
        ai.reply(/\/api\/v1\/agent\/agent-1\/chat(\/stream)?$/, 200, { answer: 'ok', citations: [], confidence: 'High' })
        const res = new FakeSSEResponse()
        const next = sinon.stub()
        const req = {
          headers,
          params: { agentKey: AGENT_KEY },
          body: { query: 'What changed in the release?' },
          query: {},
          user: { userId: OWNER, orgId: ORG, email: 'owner@example.com' },
          context: { requestId: 'req-agent-access' },
        }
        if (scheduled) {
          markScheduledTurn(req as never, {
            scheduleId: 's',
            firingId: 'f',
            conversationId: new mongoose.Types.ObjectId().toString(),
            title: 't',
            deadlineAt: Date.now() + 60_000,
            ...(scheduled === 'checked' ? { agentChecked: true as const } : {}),
          })
        }
        await route.make(turnDeps({ agentAccess: { authorizeRun } }))(req as never, res as never, next as never)
        await settle()
        return { store, ai, res, next, error: next.firstCall?.args[0] as HttpError | undefined }
      }

      it('a missing or forbidden agent is a 404 with no conversation, no message and no AI call', async () => {
        const authorizeRun = sinon.stub().resolves(null)
        const r = await send(authorizeRun)
        expect(r.error?.statusCode).to.equal(404)
        expect(r.store.sessions).to.have.length(0)
        expect(r.store.writes).to.have.length(0)
        expect(r.ai.calls).to.have.length(0)
        expect(authorizeRun.calledOnce).to.equal(true)
        expect(authorizeRun.firstCall.args[0]).to.include({ agentKey: AGENT_KEY, authorization: 'Bearer user-token', mcpFirstUse: true })
      })

      it('a scheduled turn the runner did not check is checked here: an agent its owner can no longer run stores nothing', async () => {
        const authorizeRun = sinon.stub().resolves(null)
        const r = await send(authorizeRun, { authorization: 'Bearer owner-token' }, 'unchecked')
        expect(r.error?.statusCode).to.equal(404)
        expect(authorizeRun.calledOnce).to.equal(true)
        expect(r.store.sessions).to.have.length(0)
        expect(r.store.writes).to.have.length(0)
        expect(r.ai.calls).to.have.length(0)
      })

      it('a scheduled turn the runner already checked is not asked again: the runner\'s answer is the one its firer settles', async () => {
        const authorizeRun = sinon.stub().resolves(null)
        const r = await send(authorizeRun, { authorization: 'Bearer owner-token' }, 'checked')
        expect(authorizeRun.called).to.equal(false)
        expect(r.error, String(r.error?.message)).to.equal(undefined)
        expect(r.store.sessions).to.have.length(1)
      })

      it('an agent check that cannot be answered is a 503 with nothing stored', async () => {
        const r = await send(sinon.stub().rejects(new Error('query service down')))
        expect(r.error?.statusCode).to.equal(503)
        expect(r.store.sessions).to.have.length(0)
        expect(r.store.writes).to.have.length(0)
      })

      it('a request with no credential is refused before the check and stores nothing', async () => {
        const authorizeRun = sinon.stub().resolves({})
        const r = await send(authorizeRun, {})
        expect(r.error?.statusCode).to.equal(401)
        expect(authorizeRun.called).to.equal(false)
        expect(r.store.sessions).to.have.length(0)
      })

      it('an agent the caller may run is served as before', async () => {
        const r = await send(sinon.stub().resolves({}))
        expect(r.error, String(r.error?.message)).to.equal(undefined)
        expect(r.store.sessions).to.have.length(1)
      })
    })
  }
})
