import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import * as controller from '../../../../src/modules/enterprise_search/controller/es_controller'
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware'
import { FakeSSEResponse, InMemoryChatStore, oid, settle } from './chat-test-harness'
import { withOwnerGrant } from '../helpers/conversation-grant'
import { inRequestOrg } from '../../../helpers/request-org-context'
import { captureLogRecords, inRequestContext, newRequestId, recordsOf } from '../../../helpers/log-capture'

const ORG = oid()
const OWNER = oid()
const AGENT_KEY = 'agent-1'
const appConfig = { aiBackend: 'http://ai.test', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' } as never

/**
 * Reads one chat, then hands what the handler passed to `next` to the production error middleware, as Express would,
 * all as one request. Without `granted` the request reaches the handler as if no access guard were mounted.
 */
async function read(conversationId: string, { agent = false, granted = true } = {}) {
  const request = {
    method: 'GET',
    path: `/${conversationId}`,
    headers: {},
    params: { conversationId, ...(agent && { agentKey: AGENT_KEY }) },
    query: {},
    body: {},
    user: { userId: OWNER, orgId: ORG },
    context: {},
  }
  const req = granted ? withOwnerGrant(request) : request
  const handler = inRequestOrg(agent ? controller.getAgentConversationById(appConfig) : controller.getConversationById(appConfig))
  const res = new FakeSSEResponse()
  const next = sinon.stub()
  const records = captureLogRecords()
  const requestId = newRequestId('read-chat')
  await inRequestContext(requestId, async () => {
    await handler(req as never, res as never, next as never)
    if (next.called) ErrorMiddleware.handleError()(next.firstCall.args[0], req as never, res as never, sinon.stub() as never)
    await settle()
  })
  return { next, res, lines: recordsOf(records, requestId).filter((r) => r.level !== 'debug') }
}

describe('reading one chat: a failure is logged once, by the error middleware', () => {
  let store: InMemoryChatStore

  beforeEach(() => {
    store = new InMemoryChatStore()
    store.install()
  })

  afterEach(() => sinon.restore())

  it('an archived chat is answered 404 and written once, at WARNING', async () => {
    const session = store.addSession({ orgId: ORG, userId: OWNER, initiator: OWNER, isArchived: true })
    const conversationId = String(session._id)

    const { next, res, lines } = await read(conversationId)

    expect(next.callCount).to.equal(1)
    expect(res.statusCode).to.equal(404)
    expect((res.jsonBody as { error: { message: string } }).error.message).to.equal('Conversation not found')
    expect(lines.map((r) => `${r.level} ${r.message}`)).to.deep.equal(['warning http.request.error'])
    expect(lines[0]?.status).to.equal(404)
  })

  for (const agent of [false, true]) {
    const kind = agent ? 'agent chat' : 'chat'

    it(`${kind}: one removed after the access check is answered 404 and written once, at WARNING`, async () => {
      const { next, res, lines } = await read(String(oid()), { agent })

      expect(next.callCount).to.equal(1)
      expect(res.statusCode).to.equal(404)
      expect(lines.map((r) => `${r.level} ${r.message}`)).to.deep.equal(['warning http.request.error'])
    })

    it(`${kind}: a failure of our own is answered 500 and written once, at ERROR`, async () => {
      const { next, res, lines } = await read(String(oid()), { agent, granted: false })

      expect(next.callCount).to.equal(1)
      expect(res.statusCode).to.equal(500)
      expect(lines.map((r) => `${r.level} ${r.message}`)).to.deep.equal(['error http.request.error'])
    })
  }
})
