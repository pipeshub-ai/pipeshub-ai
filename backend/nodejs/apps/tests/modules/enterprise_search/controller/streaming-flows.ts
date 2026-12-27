/** Drives each streaming chat handler against the in-memory store and fake AI service. */
import { withOwnerGrant } from '../helpers/conversation-grant'
import { asRequestUser } from '../../../helpers/request-org-context'
import * as controllerModule from '../../../../src/modules/enterprise_search/controller/es_controller'
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema'
import { behindGuard, realGuards } from '../helpers/guarded-chat'
import { turnDeps } from '../helpers/turn-deps'
import { FakeAIBackend, FakeSSEResponse, InMemoryChatStore, oid, settle } from './chat-test-harness'

export type Controller = typeof controllerModule
export type StreamHandler = (req: never, res: never, next?: never) => Promise<unknown>
type SessionDoc = InstanceType<typeof ChatSession>

export const appConfig = { aiBackend: 'http://ai.test', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' } as never
export const ORG = oid()
export const OWNER = oid()
export const AGENT_KEY = 'agent-1'
export const RUN = 'run-root'

export interface Prepared {
  params: Record<string, string>
  body: Record<string, unknown>
  existing?: SessionDoc
  replacedMessageId?: string
}

export interface Flow {
  name: string
  handler: (c: Controller) => StreamHandler
  prepare: (store: InMemoryChatStore) => Prepared
  aiPath: string
  agent: boolean
  regenerate: boolean
}

/** The stored answer a regenerate flow starts from. */
export const SEEDED_ANSWER = 'An older answer.'

export const seedConversation = (store: InMemoryChatStore, agent: boolean): { session: SessionDoc; botId: string } => {
  const session = store.addSession({
    orgId: ORG,
    userId: OWNER,
    initiator: OWNER,
    title: 'Earlier chat',
    sessionType: agent ? 'agent' : 'chat',
    ...(agent ? { agentKey: AGENT_KEY, conversationSource: 'agent_chat' } : {}),
  })
  store.addMessage(session, { messageType: 'user_query', content: 'What changed in the release?' })
  const bot = store.addMessage(session, { messageType: 'bot_response', content: SEEDED_ANSWER })
  store.writes.length = 0
  return { session, botId: String(bot._id) }
}

/** The seeded answers are the chat loop's: the harness has no run of theirs. */
const chatLoopRuns = () => ({ hasRun: async () => false })

export const flows: Flow[] = [
  {
    name: 'streamChat',
    handler: (c) => c.streamChat(appConfig, turnDeps({ appConfig })) as StreamHandler,
    prepare: () => ({ params: {}, body: { query: 'What changed in the release?' } }),
    aiPath: '/api/v1/chat/stream',
    agent: false,
    regenerate: false,
  },
  {
    name: 'addMessageStream',
    handler: (c) => behindGuard(realGuards(), 'send', c.addMessageStream(appConfig, turnDeps({ appConfig })) as StreamHandler) as StreamHandler,
    prepare: (store) => {
      const { session } = seedConversation(store, false)
      return { params: { conversationId: String(session._id) }, body: { query: 'And the one before?' }, existing: session }
    },
    aiPath: '/api/v1/chat/stream',
    agent: false,
    regenerate: false,
  },
  {
    name: 'regenerateAnswers',
    handler: (c) => behindGuard(realGuards(), 'regenerate', c.regenerateAnswers(appConfig, turnDeps({ appConfig, runJournal: chatLoopRuns })) as StreamHandler) as StreamHandler,
    prepare: (store) => {
      const { session, botId } = seedConversation(store, false)
      return { params: { conversationId: String(session._id), messageId: botId }, body: {}, existing: session, replacedMessageId: botId }
    },
    aiPath: '/api/v1/chat/stream',
    agent: false,
    regenerate: true,
  },
  {
    name: 'streamAgentConversation',
    handler: (c) => c.streamAgentConversation(appConfig, turnDeps({ appConfig })) as StreamHandler,
    prepare: () => ({ params: { agentKey: AGENT_KEY }, body: { query: 'Summarise the roadmap' } }),
    aiPath: `/api/v1/agent/${AGENT_KEY}/chat/stream`,
    agent: true,
    regenerate: false,
  },
  {
    name: 'addMessageStreamToAgentConversation',
    handler: (c) => c.addMessageStreamToAgentConversation(appConfig, turnDeps({ appConfig })) as StreamHandler,
    prepare: (store) => {
      const { session } = seedConversation(store, true)
      return { params: { conversationId: String(session._id), agentKey: AGENT_KEY }, body: { query: 'More detail please' }, existing: session }
    },
    aiPath: `/api/v1/agent/${AGENT_KEY}/chat/stream`,
    agent: true,
    regenerate: false,
  },
  {
    name: 'regenerateAgentAnswers',
    handler: (c) => c.regenerateAgentAnswers(appConfig, turnDeps({ appConfig, runJournal: chatLoopRuns })) as StreamHandler,
    prepare: (store) => {
      const { session, botId } = seedConversation(store, true)
      return {
        params: { conversationId: String(session._id), agentKey: AGENT_KEY, messageId: botId },
        body: {},
        existing: session,
        replacedMessageId: botId,
      }
    },
    aiPath: `/api/v1/agent/${AGENT_KEY}/chat/stream`,
    agent: true,
    regenerate: true,
  },
]

/**
 * The same flow, its regenerate asked of an earlier failure: the row holds no answer, so a run that fails or is ended
 * writes over it, as a send writes its own row. (`regenerate-keeps-answer.test.ts` has the regenerate of an answer.)
 */
export const overFailure = (flow: Flow): Flow =>
  flow.regenerate
    ? {
        ...flow,
        prepare: (store) => {
          const prepared = flow.prepare(store)
          store.messages.find((m) => String(m._id) === prepared.replacedMessageId)!.set({ messageType: 'error' })
          return prepared
        },
      }
    : flow

export interface Run {
  store: InMemoryChatStore
  ai: FakeAIBackend
  res: FakeSSEResponse
  prepared: Prepared
  /** The handler's promise, for a run started with `wait: false`. */
  done: Promise<unknown>
  conversation: () => SessionDoc
  messages: () => Array<Record<string, unknown>>
  answer: () => Record<string, unknown> | undefined
}

/**
 * Runs `fn` as the auth middleware runs the owner's request: in the owner's org. A fake timer fires in the context of
 * whoever ticks it, where a real one carries the request's: a test that ticks a run's timers ticks them through this.
 */
export const asOwnerRequest = <T>(fn: () => T): T => asRequestUser({ userId: String(OWNER), orgId: String(ORG) }, fn)

export const requestFor = (prepared: Prepared): Record<string, unknown> =>
  withOwnerGrant({
    headers: { authorization: 'Bearer token' },
    params: prepared.params,
    body: prepared.body,
    query: {},
    user: { userId: OWNER, orgId: ORG, email: 'owner@example.com' },
    context: { requestId: 'req-stream' },
  })

/**
 * Sends the same request again to the same conversation and fake AI service, the way a
 * reloaded tab would. Returns before the handler finishes so a test can drive time.
 */
export function sendAgain(flow: Flow, run: Run, c: Controller = controllerModule): { res: FakeSSEResponse; done: Promise<unknown> } {
  const res = new FakeSSEResponse()
  const done = asOwnerRequest(() => flow.handler(c)(requestFor(run.prepared) as never, res as never))
  return { res, done }
}

/** Starts one streaming request against the real controller and returns handles to drive and inspect it. */
export async function startStream(
  flow: Flow,
  c: Controller = controllerModule,
  before?: (ai: FakeAIBackend) => void,
  options: { wait?: boolean } = {},
): Promise<Run> {
  // A run holds its own copy of the conversation, as it does against MongoDB.
  const store = new InMemoryChatStore({ copies: true })
  const ai = new FakeAIBackend()
  store.install()
  ai.install()
  before?.(ai)
  // The final frame is the asker's view, so the AI service is asked which cited records they can read; as the real
  // one does for their own answer, it grants them all. A reply registered in `before` comes first and wins.
  ai.replyWith(/\/chat\/records\/access/, (call) => ({
    status: 200,
    body: { accessible: (call.body.recordIds as string[] | undefined) ?? [], accessibleUrls: [], unmatchedUrls: [] },
  }))
  const prepared = flow.prepare(store)
  const res = new FakeSSEResponse()
  const done = asOwnerRequest(() => flow.handler(c)(requestFor(prepared) as never, res as never))
  if (options.wait !== false) await done
  await settle()
  const conversation = (): SessionDoc => {
    const doc = prepared.existing ?? store.sessions[0]
    if (!doc) throw new Error('no conversation was created')
    return doc
  }
  const messages = (): Array<Record<string, unknown>> => store.messagesOf(conversation()._id)
  const answer = (): Record<string, unknown> | undefined =>
    prepared.replacedMessageId
      ? messages().find((m) => String(m._id) === prepared.replacedMessageId)
      : messages()
          .filter((m) => m.messageType === 'bot_response' || m.messageType === 'error')
          .at(-1)
  return { store, ai, res, prepared, done, conversation, messages, answer }
}

export const delta = (text: string, extra: Record<string, unknown> = {}): Record<string, unknown> => ({
  runId: RUN,
  messageId: 'm1',
  delta: text,
  ...extra,
})

export const finalAnswer = (answer: string): Record<string, unknown> => ({
  runId: RUN,
  result: { answer, citations: [], confidence: 'High' },
})


