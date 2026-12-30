import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { HarnessSessionForkStore } from '../../../../src/libs/repositories/agent-harness/session-forks/mongo'
import { AgentSessionForkModel } from '../../../../src/libs/repositories/agent-harness/session-forks/schema/session-forks.schema'
import { SessionForkService } from '../../../../src/modules/agent-harness/application/session-fork-service'
import { sourcesForCopier } from '../../../../src/modules/enterprise_search/utils/fork-conversation'
import { answersShownTo } from '../../../../src/modules/enterprise_search/adapters/shown-answers'
import { resetVisibility } from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { accessCheckBreakers } from '../../../../src/modules/enterprise_search/utils/access-check-breaker'
import { configureHeldSources } from '../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { conversationForViewer, getMessages } from '../../../../src/modules/enterprise_search/utils/utils'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { asRequestUser } from '../../../helpers/request-org-context'
import { FakeAIBackend, InMemoryChatStore, oid } from '../controller/chat-test-harness'

/** "Continue privately": the copy the service writes, read back on its page as its owner reads it. */

const AGENT = 'svc-agent'
const REC = 'rec-of-the-agent'
const FACT = 'The budget is 4.2M'
const appConfig = { aiBackend: 'http://ai.test', iamBackend: 'http://iam.test', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' } as never

describe('a private copy of a chat, read back on its page', () => {
  let agentOpens: boolean
  let status: number
  const [orgId, dana, bob] = [String(oid()), String(oid()), String(oid())]
  const inOrg = <T>(f: () => Promise<T>): Promise<T> => asRequestUser({ orgId }, f)

  beforeEach(() => {
    agentOpens = true
    status = 200
    accessCheckBreakers.reset()
    registerAppUpstreams(appConfig)
    const backend = new FakeAIBackend()
    backend.install()
    backend.replyWith(/\/api\/v1\/chat\/records\/access$/, ({ body }) => ({
      status,
      body: {
        ...(body.agentKey !== undefined && { agentKey: body.agentKey }),
        // Bob opens the record himself: only the agent's loss of it can close the answer.
        accessible: body.agentKey === undefined || agentOpens ? body.recordIds : [],
        accessibleUrls: [], unmatchedUrls: [], deleted: [], published: [], publishedUnread: [], names: {},
      },
    }))
  })
  afterEach(() => {
    configureHeldSources(undefined)
    resetVisibility()
    registerUpstreams({})
    sinon.restore()
  })

  const world = () => {
    const store = new InMemoryChatStore()
    store.install()
    const chat = store.addSession({
      orgId, userId: dana, initiator: dana, title: 'Budget', sessionType: 'agent', agentKey: AGENT, isShared: true, sharedWith: [{ userId: bob, accessLevel: 'write' }],
    } as never)
    store.addMessage(chat, { messageType: 'user_query', content: 'budget?', authorUserId: dana } as never)
    store.addMessage(chat, {
      messageType: 'bot_response', requestedBy: dana, content: FACT, citations: [], label: { complete: true, sources: [] },
      sourcesRead: { recordIds: [REC], complete: true, asAgent: true }, sourcesGiven: { recordIds: [], complete: true },
    } as never)
    const copyId = String(oid())
    sinon.stub(AgentSessionForkModel, 'findById').returns({ read: () => ({ lean: async () => null }) } as never)
    sinon.stub(AgentSessionForkModel, 'findOneAndUpdate').returns({ lean: async () => ({ forkSessionId: copyId, result: null }) } as never)
    sinon.stub(AgentSessionForkModel, 'updateOne').resolves({ matchedCount: 1 } as never)
    const forks = new HarnessSessionForkStore()
    // The schema drops the label from every object the in-memory store hands out: as the query asks for it, by name.
    const read = forks.source.bind(forks)
    forks.source = async (scope) => {
      const source = await read(scope)
      for (const message of source?.messages ?? []) message.label = { complete: true, sources: [] }
      return source
    }
    const service = new SessionForkService({
      store: forks,
      runs: { runsOf: async () => [] } as never,
      journal: { lastSeq: async () => ({}) },
      recorder: { forked: async () => undefined } as never,
      citations: { passingAnswers: async (_viewer: unknown, turns: Array<{ id: string }>) => new Set(turns.map((t) => t.id)), decide: async () => ({ shows: () => true }) } as never,
      shown: answersShownTo(() => appConfig),
      sources: sourcesForCopier,
      artifacts: {} as never,
      copier: null,
      workspaces: null,
      transaction: (work) => work({} as never),
      newSessionId: () => copyId,
    })
    const copy = () => inOrg(() => service.fork({ orgId, sessionId: String(chat._id), actorId: bob, agentKey: AGENT, requestKey: 'key-1', authorization: `Bearer ${bob}` }))
    const page = async (): Promise<string> => {
      accessCheckBreakers.reset()
      const messages = await inOrg(() => getMessages(copyId, { orgId, populateCitations: true }))
      const session = { _id: copyId, orgId, userId: bob, initiator: bob, sessionType: 'agent', agentKey: AGENT }
      return JSON.stringify(await inOrg(async () => conversationForViewer(appConfig, { userId: bob, orgId }, { ...session, messages } as never, {} as never)))
    }
    return { store, copyId, copy, page }
  }

  it('shows the answer while the agent can open what it read, hides it once it can\'t, and shows it again after', async () => {
    const { copy, page } = world()
    await copy()
    expect(await page()).to.include(FACT)
    agentOpens = false
    expect(await page()).to.not.include(FACT)
    agentOpens = true
    expect(await page()).to.include(FACT)
  })

  it('while the check is down nothing is copied; the next try has the answer', async () => {
    const { store, copyId, copy, page } = world()
    status = 503
    expect(((await copy().catch((e: unknown) => e)) as Error).name).to.equal('HarnessUnavailableError')
    expect(store.session(copyId), 'no copy is left').to.equal(undefined)
    status = 200
    accessCheckBreakers.reset()
    await copy()
    expect(await page()).to.include(FACT)
  })

  it("while an older answer's run can't be asked nothing is copied; the next try has the answer", async () => {
    const { store, copyId, copy, page } = world()
    const chat = store.sessions[0]!
    // From before its lists said whether a memory reached it.
    store.addMessage(chat, { messageType: 'user_query', content: 'and before?', authorUserId: bob } as never)
    store.addMessage(chat, { messageType: 'bot_response', requestedBy: bob, runId: 'run-old', content: 'It was 4M', citations: [], sourcesRead: { recordIds: [], complete: true }, sourcesGiven: { recordIds: [], complete: true } } as never)
    configureHeldSources(undefined, async () => { throw new Error('journal down') })
    const refused = (await copy().catch((e: unknown) => e)) as Error
    expect(refused.name).to.equal('HarnessUnavailableError')
    expect(refused.message).to.equal('This conversation cannot be copied right now. Please try again in a moment.')
    expect(store.session(copyId), 'no copy is left').to.equal(undefined)
    configureHeldSources(undefined, async () => false)
    await copy()
    expect(await page()).to.include(FACT)
  })
})
