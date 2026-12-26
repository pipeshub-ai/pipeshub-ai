import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import * as controller from '../../../../src/modules/enterprise_search/controller/es_controller'
import { configureVisibility, resetVisibility } from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { behindGuard, guardedProject, realGuards } from '../helpers/guarded-chat'
import { recordCitation } from '../../agent-harness/support/citations'
import { inRequestOrg } from '../../../helpers/request-org-context'
import { FakeAIBackend, FakeSSEResponse, InMemoryChatStore, oid, settle } from './chat-test-harness'
import { accessCheckBreakers } from '../../../../src/modules/enterprise_search/utils/access-check-breaker'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'

/**
 * Someone an agent is shared with chats with it in their own agent chat. Every question there carries the agent's own
 * knowledge in its filters (`mentioned: false`): the agent owner's collection, a connector. The run only narrowed its
 * search to it, as the asker (or, for a service agent, as the agent), so the asker never read anything of it they can't
 * open. Their own answer is shown to them, whether answer labels are on or off and whatever its label says. A source
 * they named with @ and a record the answer cites still count, and the same filter in an ordinary chat hides as before.
 */

const appConfig = {
  aiBackend: 'http://ai.test',
  iamBackend: 'http://iam.test',
  jwtSecret: 'test-jwt-secret',
  scopedJwtSecret: 'test-scoped-secret',
} as never

const ORG = oid()
const ASKER = oid()
const AGENT_KEY = 'shared-agent'
const UNCONFIRMED = { redacted: true, reason: 'access_check_unavailable' }
const LOST = { redacted: true, reason: 'no_longer_accessible' }

const AGENT_KNOWLEDGE = {
  apps: [{ id: 'app-owner-connector', name: 'Their connector', nodeType: 'app', mentioned: false }],
  kb: [{ id: 'kb-owner-private', name: 'Their private collection', nodeType: 'kb', mentioned: false }],
}

/** The answer as the harness stores it in a 1:1 chat: no asker named, and a label only its asker may rely on. */
const harnessAnswer = (extra: Record<string, unknown> = {}) => ({
  messageType: 'bot_response',
  content: 'Paris',
  citations: [],
  labelVer: 'v1',
  provenance: {
    v: 5,
    ver: 'v1',
    contentHash: '',
    direct: { records: [], vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] },
    parents: [],
    complete: false,
    tagset: 2,
    pub: false,
    incomplete: ['harness_label_incomplete'],
  },
  ...extra,
})

type JsonHandler = (req: never, res: never, next: never) => Promise<unknown>

describe("an agent's chat: its asker's own answers are not hidden for the agent's knowledge", () => {
  let store: InMemoryChatStore
  /** What the agent itself can open, and whether the access check can answer for it. */
  let agentOpens: string[]
  let agentStatus: number

  beforeEach(() => {
    registerAppUpstreams(appConfig)
    store = new InMemoryChatStore()
    store.install()
    const ai = new FakeAIBackend()
    ai.install()
    // The asker opens nothing the agent knows, nor any record named below.
    agentOpens = ['rec-cited']
    agentStatus = 200
    accessCheckBreakers.reset()
    ai.replyWith(/\/api\/v1\/chat\/records\/access$/, ({ body }) =>
      body.agentKey === undefined
        ? { status: 200, body: { accessible: [], accessibleUrls: [], unmatchedUrls: [] } }
        : {
            status: agentStatus,
            body: {
              agentKey: body.agentKey,
              accessible: body.agentKey === AGENT_KEY ? (body.recordIds as string[]).filter((id) => agentOpens.includes(id)) : [],
              accessibleUrls: [],
              unmatchedUrls: [],
            },
          },
    )
  })
  afterEach(() => {
    sinon.restore()
    resetVisibility()
    registerUpstreams({})
  })

  /** The asker's own chat (an agent's, or an ordinary one) with one turn, read through its route as the asker. */
  const read = async (opts: { agent: boolean; filters?: object; answer?: Record<string, unknown> }) => {
    const session = store.addSession({
      orgId: ORG,
      userId: ASKER,
      initiator: ASKER,
      title: 'Capital',
      ...(opts.agent ? { sessionType: 'agent', agentKey: AGENT_KEY, conversationSource: 'agent_chat' } : { sessionType: 'chat' }),
    })
    store.addMessage(session, {
      messageType: 'user_query',
      content: 'What is the capital of France? One word.',
      appliedFilters: opts.filters ?? AGENT_KNOWLEDGE,
    })
    const written = store.addMessage(session, harnessAnswer(opts.answer))
    return (await open(session, opts.agent)).find((m) => String(m._id) === String(written._id))
  }

  /** The messages of a chat, read through its route as the asker. */
  const open = async (session: { _id: unknown }, agent = false) => {
    const handler = agent
      ? behindGuard(realGuards(), 'read', controller.getAgentConversationById(appConfig) as JsonHandler, 'agent')
      : behindGuard(realGuards(), 'read', controller.getConversationById(appConfig) as JsonHandler, 'chat')
    const req = {
      headers: { authorization: 'Bearer token' },
      params: { conversationId: String(session._id), ...(agent && { agentKey: AGENT_KEY }) },
      body: {},
      query: {},
      user: { userId: String(ASKER), orgId: String(ORG), email: 'someone@example.com' },
      context: { requestId: 'req-agent-own-answer' },
    } as never
    const res = new FakeSSEResponse()
    const next = sinon.stub()
    await inRequestOrg(handler as JsonHandler)(req, res as never, next as never)
    await settle()
    sinon.assert.notCalled(next)
    return (res.jsonBody as { conversation: { messages: Array<Record<string, unknown>> } }).conversation.messages
  }

  describe('an answer put in other words follows the one it was made from', () => {
    const CITED = 'rec-cited'
    const PROJECT = oid()
    const NONE = { recordIds: [], complete: true }
    const filters = { kb: [{ id: 'kb-of-the-chat', name: 'Plans', nodeType: 'kb', mentioned: false }] }

    for (const [chat, fields] of Object.entries({ 'a project chat': { projectId: PROJECT }, 'an ordinary chat': {} })) {
      for (const [sent, appliedFilters] of Object.entries({ 'sources named': filters, 'no source named': undefined })) {
        it(`${chat}, ${sent}: both are hidden once the source is closed to the asker`, async () => {
          guardedProject({ _id: PROJECT, orgId: ORG, userId: ASKER }, [])
          configureVisibility({ switchAt: async () => undefined, labelRule: async () => false, closures: undefined })
          const session = store.addSession({ orgId: ORG, userId: ASKER, initiator: ASKER, title: 'Plans', sessionType: 'chat', ...fields })
          const turn = (content: string, over: Record<string, unknown>) => {
            store.addMessage(session, { messageType: 'user_query', content: 'q', ...(appliedFilters && { appliedFilters }) })
            store.addMessage(session, { messageType: 'bot_response', content, ...over } as never)
          }
          const cited = store.addCitation({ ...recordCitation(CITED, 1), metadata: { ...(recordCitation(CITED, 1).metadata as object), orgId: String(ORG) } })
          turn('It is Birch.', { citations: [{ citationId: cited._id }], sourcesRead: { recordIds: [CITED], complete: true }, sourcesGiven: NONE })
          turn('Put differently: Birch.', { sourcesRead: NONE, sourcesGiven: { recordIds: [CITED], complete: true } })

          const messages = await open(session)
          const answers = messages.filter((m) => m.messageType === 'bot_response')

          expect(answers.map((m) => m.answerHidden)).to.deep.equal([LOST, LOST])
          expect(JSON.stringify(messages)).to.not.include('Birch')
        })
      }

      it(`${chat}: a source its questions only searched, lost and used by no answer`, async () => {
        guardedProject({ _id: PROJECT, orgId: ORG, userId: ASKER }, [])
        configureVisibility({ switchAt: async () => undefined, labelRule: async () => false, closures: undefined })
        const session = store.addSession({ orgId: ORG, userId: ASKER, initiator: ASKER, title: 'Plans', sessionType: 'chat', ...fields })
        for (const content of ['Hello.', 'Hello again.']) {
          store.addMessage(session, { messageType: 'user_query', content: 'q', appliedFilters: filters })
          store.addMessage(session, { messageType: 'bot_response', content, sourcesRead: NONE, sourcesGiven: NONE } as never)
        }
        const answers = (await open(session)).filter((m) => m.messageType === 'bot_response')
        // A project's own source is not its asker's to lose; one picked in an ordinary chat is.
        const hidden = 'projectId' in fields ? undefined : LOST
        expect(answers.map((m) => m.answerHidden)).to.deep.equal([hidden, hidden])
      })

      it(`${chat}: an answer that shows no source and the next one given it are hidden, one that read nothing stays`, async () => {
        guardedProject({ _id: PROJECT, orgId: ORG, userId: ASKER }, [])
        configureVisibility({ switchAt: async () => undefined, labelRule: async () => false, closures: undefined })
        const session = store.addSession({ orgId: ORG, userId: ASKER, initiator: ASKER, title: 'Plans', sessionType: 'chat', ...fields })
        const read = { recordIds: [CITED], complete: true }
        for (const [content, sourcesRead, sourcesGiven] of [
          ['It is Birch.', read, NONE],
          ['Put differently: Birch.', NONE, read],
          ['Hello.', NONE, NONE],
        ] as const) {
          store.addMessage(session, { messageType: 'user_query', content: 'q' })
          store.addMessage(session, { messageType: 'bot_response', content, sourcesRead, sourcesGiven } as never)
        }
        const messages = await open(session)
        expect(messages.filter((m) => m.messageType === 'bot_response').map((m) => m.answerHidden)).to.deep.equal([LOST, LOST, undefined])
        expect(JSON.stringify(messages)).to.not.include('Birch')
      })
    }
  })

  for (const labelsOn of [true, false]) {
    describe(`answer labels ${labelsOn ? 'on' : 'off'}`, () => {
      beforeEach(() => configureVisibility({ switchAt: async () => undefined, labelRule: async () => labelsOn, closures: undefined }))

      it('shows the asker their answer when they can open none of the agent’s knowledge', async () => {
        const shown = await read({ agent: true })

        expect(shown).to.not.have.property('answerHidden')
        expect(shown?.content).to.equal('Paris')
      })

      it('still hides it when the question names with @ a source the asker can’t open', async () => {
        const named = { ...AGENT_KNOWLEDGE, records: [{ id: 'rec-named', name: 'Named', nodeType: 'record', mentioned: true }] }

        expect((await read({ agent: true, filters: named }))?.answerHidden).to.deep.equal(LOST)
      })

      it('still hides it when the answer cites a record the asker can’t open', async () => {
        // A reference stores its record in its metadata (`referenceDataItemSchema`).
        const citing = { referenceData: [{ name: 'Cited', metadata: { recordId: 'rec-cited' } }] }

        expect((await read({ agent: true, answer: citing }))?.answerHidden).to.deep.equal(LOST)
      })

      describe('of a service agent, whose run read the cited record as the agent', () => {
        const NAMED = { id: 'rec-cited', name: 'Cited', nodeType: 'record', mentioned: true }
        const readBy = (asAgent: boolean) => ({
          referenceData: [{ name: 'Cited', metadata: { recordId: 'rec-cited' } }],
          sourcesRead: { recordIds: ['rec-cited'], complete: true, ...(asAgent && { asAgent }) },
        })

        it('shows the asker the answer, and hides one their own run read', async () => {
          expect(await read({ agent: true, answer: readBy(true) })).to.not.have.property('answerHidden')
          expect((await read({ agent: true, answer: readBy(false) }))?.answerHidden).to.deep.equal(LOST)
        })

        it('hides it once the agent can no longer open the record, and only then; a check that cannot answer says try again', async () => {
          agentOpens = []
          expect((await read({ agent: true, answer: readBy(true) }))?.answerHidden).to.deep.equal(LOST)
          agentOpens = ['rec-cited']
          expect(await read({ agent: true, answer: readBy(true) })).to.not.have.property('answerHidden')
          agentStatus = 503
          expect((await read({ agent: true, answer: readBy(true) }))?.answerHidden).to.deep.equal(UNCONFIRMED)
        })

        it('still hides it when the asker named that record with @', async () => {
          const filters = { ...AGENT_KNOWLEDGE, records: [NAMED] }

          expect((await read({ agent: true, filters, answer: readBy(true) }))?.answerHidden).to.deep.equal(LOST)
        })
      })

      it('hides it in an ordinary chat whose question picked a collection the asker can’t open, as before', async () => {
        expect((await read({ agent: false }))?.answerHidden).to.deep.equal(LOST)
      })
    })
  }
})
