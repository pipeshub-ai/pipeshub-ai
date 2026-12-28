import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { NextFunction, Response } from 'express'
import { setConversationProject as setConversationProjectHandler } from '../../../../src/modules/enterprise_search/controller/es_controller'
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema'
import { ProjectsFeature } from '../../../../src/modules/projects/utils/projects-feature'
import { ProjectService } from '../../../../src/modules/projects/services/project.service'
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware'
import { ForbiddenError, NotFoundError } from '../../../../src/libs/errors/http.errors'
import { AuthenticatedUserRequest } from '../../../../src/libs/middlewares/types'
import { withOwnerGrant } from '../helpers/conversation-grant'
import { inRequestOrg } from '../../../helpers/request-org-context'
import { captureLogRecords, inRequestContext, LogRecord, newRequestId, recordsOf } from '../../../helpers/log-capture'

const setConversationProject = inRequestOrg(setConversationProjectHandler)

const USER_ID = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const ORG_ID = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const CONVERSATION_ID = 'cccccccccccccccccccccccc'
const PROJECT_ID = 'dddddddddddddddddddddddd'

describe('setConversationProject: a failed move is logged once, by the error middleware', () => {
  let records: LogRecord[]

  beforeEach(() => {
    sinon.stub(ProjectsFeature, 'isEnabled').resolves(true)
    sinon.stub(ChatSession, 'findOne').resolves({ _id: CONVERSATION_ID } as never)
    records = captureLogRecords()
  })

  afterEach(() => {
    sinon.restore()
  })

  /** Moves the chat into the project, then hands any error to the production error middleware, as the router does. */
  const moveAndAnswer = async (requestId: string): Promise<{ status: number; error: unknown }> => {
    const fields: Partial<AuthenticatedUserRequest> = {
      method: 'PUT',
      headers: {},
      body: { projectId: PROJECT_ID },
      params: { conversationId: CONVERSATION_ID },
      query: {},
      user: { userId: USER_ID, orgId: ORG_ID },
      context: { requestId } as AuthenticatedUserRequest['context'],
    }
    const req = withOwnerGrant(fields) as AuthenticatedUserRequest
    const res = { status: sinon.stub(), json: sinon.stub(), setHeader: sinon.stub(), headersSent: false }
    res.status.returns(res)
    res.json.returns(res)
    const next = sinon.stub()
    await inRequestContext(requestId, async () => {
      await setConversationProject(req, res as unknown as Response, next as unknown as NextFunction)
      expect(next.calledOnce, 'the error is passed on').to.equal(true)
      ErrorMiddleware.handleError()(next.firstCall.args[0], req as never, res as never, sinon.stub() as never)
    })
    return { status: res.status.firstCall.args[0], error: next.firstCall.args[0] }
  }

  for (const [name, refusal, wantStatus] of [
    ['a project the mover cannot open (404)', new NotFoundError('Project not found'), 404],
    ['a role too low for the move (403)', new ForbiddenError('This action needs the viewer role on the project'), 403],
  ] as const) {
    it(`writes no ERROR line for ${name}, only the middleware's one line`, async () => {
      sinon.stub(ProjectService, 'assertAccess').rejects(refusal)
      const requestId = newRequestId('move-refused')

      const { status, error } = await moveAndAnswer(requestId)

      expect(error).to.equal(refusal)
      expect(status).to.equal(wantStatus)
      const own = recordsOf(records, requestId)
      expect(own.filter((r) => r.level === 'error'), 'no ERROR line').to.deep.equal([])
      expect(own.map((r) => r.message)).to.deep.equal(['http.request.error'])
      expect(own[0]!.level).to.not.equal('error')
    })
  }

  it('leaves a failure of our own to the middleware, which logs it once at ERROR', async () => {
    sinon.stub(ProjectService, 'assertAccess').rejects(new Error('store down'))
    const requestId = newRequestId('move-failed')

    const { status } = await moveAndAnswer(requestId)

    expect(status).to.equal(500)
    const own = recordsOf(records, requestId)
    expect(own.map((r) => [r.message, r.level])).to.deep.equal([['http.request.error', 'error']])
  })
})
