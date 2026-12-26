import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { NextFunction, Response } from 'express'
import { shareConversationById } from '../../../../src/modules/enterprise_search/controller/es_controller'
import { IConversationSharing } from '../../../../src/modules/enterprise_search/services/conversation/sharing/conversation-sharing'
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware'
import { ForbiddenError, NotFoundError } from '../../../../src/libs/errors/http.errors'
import { withLogMessage } from '../../../../src/libs/errors/base.error'
import { AuthenticatedUserRequest } from '../../../../src/libs/middlewares/types'
import { withOwnerGrant } from '../helpers/conversation-grant'
import { inRequestOrg } from '../../../helpers/request-org-context'
import { captureLogRecords, inRequestContext, newRequestId, recordsOf } from '../../../helpers/log-capture'
import { assertNotLogged } from '../../../helpers/mock-logger'

const USER_ID = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const ORG_ID = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const CONVERSATION_ID = 'cccccccccccccccccccccccc'
const RECIPIENT_ID = 'dddddddddddddddddddddddd'

const appConfig = { jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' } as never

function mockResponse(): Response {
  const res = {
    status: sinon.stub(),
    json: sinon.stub(),
    send: sinon.stub(),
    setHeader: sinon.stub(),
    getHeader: sinon.stub(),
    destroy: sinon.stub(),
    headersSent: false,
  }
  res.status.returns(res)
  res.json.returns(res)
  res.send.returns(res)
  res.setHeader.returns(res)
  return res as unknown as Response
}

/**
 * Runs `POST /:conversationId/share` with a sharing service that refuses, then hands what the handler passed to `next`
 * to the production error middleware, as Express would, all as one request.
 */
async function shareRefused(refusal: Error, body: Record<string, unknown> = { userIds: [RECIPIENT_ID] }) {
  const sharing = { share: () => Promise.reject(refusal) } as unknown as IConversationSharing
  const handler = inRequestOrg(shareConversationById(appConfig, sharing))
  const req = withOwnerGrant({
    method: 'POST',
    path: `/${CONVERSATION_ID}/share`,
    headers: {},
    body,
    params: { conversationId: CONVERSATION_ID },
    query: {},
    ip: '127.0.0.1',
    get: sinon.stub(),
    user: { userId: USER_ID, orgId: ORG_ID },
  }) as unknown as AuthenticatedUserRequest
  const records = captureLogRecords()
  const requestId = newRequestId('legacy-share')
  const next = sinon.stub()
  const res = mockResponse()
  await inRequestContext(requestId, async () => {
    await handler(req, res, next as unknown as NextFunction)
    if (next.called) ErrorMiddleware.handleError()(next.firstCall.args[0], req as never, res as never, sinon.stub() as unknown as NextFunction)
  })
  return { next, res, lines: recordsOf(records, requestId).filter((r) => r.level !== 'debug') }
}

describe('sharing a chat with POST /:conversationId/share: a refusal is logged once, by the error middleware', () => {
  afterEach(() => sinon.restore())

  for (const refusal of [
    new ForbiddenError('Only the person who started this chat can share it.'),
    new NotFoundError('Conversation not found'),
  ]) {
    it(`a ${String(refusal.statusCode)} is passed on and written once, at WARNING, never by the handler`, async () => {
      const { next, res, lines } = await shareRefused(refusal)

      expect(next.firstCall?.args[0]).to.equal(refusal)
      expect((res.status as unknown as sinon.SinonStub).firstCall.args[0]).to.equal(refusal.statusCode)
      expect(lines.map((r) => `${r.level} ${r.message}`)).to.deep.equal(['warning http.request.error'])
      expect(lines[0]?.status).to.equal(refusal.statusCode)
    })
  }

  it('a refusal that names people for the reader logs only its log sentence', async () => {
    const refusal = withLogMessage(new ForbiddenError('Carol Reader is not in Launch Plan.'), 'Refused people who are not in the project')
    const { res, lines } = await shareRefused(refusal)

    expect((res.json as unknown as sinon.SinonStub).firstCall.args[0].error.message).to.equal('Carol Reader is not in Launch Plan.')
    expect(lines.map((r) => `${r.level} ${r.message}`)).to.deep.equal(['warning http.request.error'])
    const requestLines = sinon.stub()
    for (const line of lines) requestLines(line)
    assertNotLogged({ info: requestLines }, 'Carol', 'Reader', 'Launch Plan')
  })

  it('the handler\'s own 400 for a missing userIds is written once, at WARNING', async () => {
    const { next, lines } = await shareRefused(new Error('not reached'), { userIds: [] })

    expect(next.firstCall?.args[0]).to.have.property('statusCode', 400)
    expect(lines.map((r) => `${r.level} ${r.message}`)).to.deep.equal(['warning http.request.error'])
  })
})
