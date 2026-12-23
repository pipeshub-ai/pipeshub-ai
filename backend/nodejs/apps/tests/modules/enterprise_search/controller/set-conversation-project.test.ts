import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import mongoose from 'mongoose'
import { NextFunction, Response } from 'express'
import {
  setConversationProject as setConversationProjectHandler,
  setConversationProjectVisibility as setConversationProjectVisibilityHandler,
} from '../../../../src/modules/enterprise_search/controller/es_controller'
import { ForbiddenError } from '../../../../src/libs/errors/http.errors'
import { AGENT_CHAT_NOT_IN_PROJECT_MESSAGE } from '../../../../src/modules/enterprise_search/utils/project-context'
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema'
import { ProjectsFeature } from '../../../../src/modules/projects/utils/projects-feature'
import { ProjectService } from '../../../../src/modules/projects/services/project.service'
import { AuthenticatedUserRequest } from '../../../../src/libs/middlewares/types'
import { withOwnerGrant } from '../helpers/conversation-grant'
import { IProjectDocument, ProjectAccess } from '../../../../src/modules/projects/types/project.interfaces'
import { testAcl } from '../helpers/test-extensions'
import { useConversationExtensions } from '../../../../src/modules/enterprise_search/services/conversation/conversation-extensions'
import { inRequestOrg } from '../../../helpers/request-org-context'
import { ConflictError } from '../../../../src/libs/errors/http.errors'
import { captureLogRecords, inRequestContext, newRequestId, recordsOf } from '../../../helpers/log-capture'

const setConversationProject = inRequestOrg(setConversationProjectHandler)
const setConversationProjectVisibility = inRequestOrg(setConversationProjectVisibilityHandler)

const USER_ID = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const ORG_ID = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const CONVERSATION_ID = 'cccccccccccccccccccccccc'
const PROJECT_ID = 'dddddddddddddddddddddddd'
const AGENT_KEY = 'agent-1'

type SessionDoc = Awaited<ReturnType<typeof ChatSession.findOneAndUpdate>>

interface MockResponse {
  status: sinon.SinonStub
  json: sinon.SinonStub
}

function createMockRequest(
  body: Record<string, unknown>,
  params: Record<string, string> = {},
): AuthenticatedUserRequest {
  const req: Partial<AuthenticatedUserRequest> = {
    headers: {},
    body,
    params: { conversationId: CONVERSATION_ID, ...params },
    query: {},
    user: { userId: USER_ID, orgId: ORG_ID },
  }
  return withOwnerGrant(req) as AuthenticatedUserRequest
}

function createMockResponse(): MockResponse {
  const res: MockResponse = { status: sinon.stub(), json: sinon.stub() }
  res.status.returns(res)
  res.json.returns(res)
  return res
}

function sessionDoc(fields: Record<string, unknown>): SessionDoc {
  return fields as unknown as SessionDoc
}

describe('setConversationProject response', () => {
  beforeEach(() => {
    // The flag is read from the worker's settings store, which an earlier test file may have connected.
    sinon.stub(ProjectsFeature, 'isEnabled').resolves(true)
  })
  beforeEach(() => useConversationExtensions({ acl: testAcl }))
  afterEach(() => useConversationExtensions(undefined))

  afterEach(() => {
    sinon.restore()
  })

  it('returns projectId and projectVisibility as null after unlinking', async () => {
    sinon.stub(ChatSession, 'findOne').resolves(sessionDoc({ _id: CONVERSATION_ID }))
    // An unlinked session has neither field; the response must still carry both keys.
    const update = sinon.stub(ChatSession, 'findOneAndUpdate').resolves(sessionDoc({ _id: CONVERSATION_ID }))

    const res = createMockResponse()
    const next = sinon.stub<[], void>()
    await setConversationProject(
      createMockRequest({ projectId: null }),
      res as unknown as Response,
      next as NextFunction,
    )

    expect(next.called).to.equal(false)
    expect(res.status.calledWith(200)).to.equal(true)
    expect(res.json.firstCall.args[0]).to.deep.equal({
      conversationId: CONVERSATION_ID,
      projectId: null,
      projectVisibility: null,
    })
    expect((update.firstCall.args[1] as Record<string, unknown>).$inc).to.deep.equal({ aclVersion: 1 })
  })

  it('returns the linked projectId and visibility', async () => {
    const projectObjectId = new mongoose.Types.ObjectId(PROJECT_ID)
    const access: ProjectAccess = {
      role: 'owner',
      project: { _id: projectObjectId } as unknown as IProjectDocument,
    }
    sinon.stub(ChatSession, 'findOne').resolves(sessionDoc({ _id: CONVERSATION_ID }))
    sinon.stub(ProjectService, 'assertAccess').resolves(access)
    sinon.stub(ProjectService, 'touchActivity').resolves()
    const update = sinon.stub(ChatSession, 'findOneAndUpdate').resolves(
      sessionDoc({ _id: CONVERSATION_ID, projectId: projectObjectId, projectVisibility: 'private' }),
    )

    const res = createMockResponse()
    await setConversationProject(
      createMockRequest({ projectId: PROJECT_ID }),
      res as unknown as Response,
      sinon.stub<[], void>() as NextFunction,
    )

    const body = res.json.firstCall.args[0]
    expect(body.projectId.toString()).to.equal(PROJECT_ID)
    expect(body.projectVisibility).to.equal('private')
    expect((update.firstCall.args[1] as Record<string, unknown>).$inc).to.deep.equal({ aclVersion: 1 })
  })

  describe('an agent chat', () => {
    const agentRoute = { agentKey: AGENT_KEY }

    const refusalOf = (next: sinon.SinonStub): unknown => {
      expect(next.calledOnce).to.equal(true)
      return next.firstCall.args[0]
    }

    it('is refused a project on the agent route, before any read or write', async () => {
      const find = sinon.stub(ChatSession, 'findOne').resolves(sessionDoc({ _id: CONVERSATION_ID, sessionType: 'agent' }) as never)
      const access = sinon.stub(ProjectService, 'assertAccess')
      const update = sinon.stub(ChatSession, 'findOneAndUpdate')
      const req = createMockRequest({ projectId: PROJECT_ID }, agentRoute)
      // The request is a move of an agent chat into a project.
      expect(req.params.agentKey).to.equal(AGENT_KEY)
      expect(req.body.projectId).to.equal(PROJECT_ID)

      const res = createMockResponse()
      const next = sinon.stub()
      await setConversationProject(req, res as unknown as Response, next as unknown as NextFunction)

      const error = refusalOf(next)
      expect(error).to.be.instanceOf(ForbiddenError)
      expect((error as ForbiddenError).message).to.equal(AGENT_CHAT_NOT_IN_PROJECT_MESSAGE)
      expect(res.status.called).to.equal(false)
      expect(find.called).to.equal(false)
      expect(access.called).to.equal(false)
      expect(update.called).to.equal(false)
    })

    it('can still be taken out of a project it is in', async () => {
      sinon.stub(ChatSession, 'findOne').resolves(
        sessionDoc({ _id: CONVERSATION_ID, sessionType: 'agent', projectId: new mongoose.Types.ObjectId(PROJECT_ID) }) as never,
      )
      const update = sinon.stub(ChatSession, 'findOneAndUpdate').resolves(sessionDoc({ _id: CONVERSATION_ID }))

      const res = createMockResponse()
      const next = sinon.stub()
      await setConversationProject(
        createMockRequest({ projectId: null }, agentRoute),
        res as unknown as Response,
        next as unknown as NextFunction,
      )

      expect(next.called).to.equal(false)
      expect(res.json.firstCall.args[0]).to.deep.equal({ conversationId: CONVERSATION_ID, projectId: null, projectVisibility: null })
      const [filter, change] = update.firstCall.args as unknown as [Record<string, unknown>, Record<string, unknown>]
      expect(filter.sessionType).to.equal('agent')
      expect(change.$unset).to.include({ projectId: '', projectVisibility: '' })
      expect(change.$inc).to.deep.equal({ aclVersion: 1 })
    })

    for (const visibility of ['project', 'private'] as const) {
      it(`is refused a project visibility ('${visibility}') on the agent route, with no write`, async () => {
        sinon.stub(ChatSession, 'findOne').resolves(
          sessionDoc({ _id: CONVERSATION_ID, sessionType: 'agent', projectId: new mongoose.Types.ObjectId(PROJECT_ID) }) as never,
        )
        const update = sinon.stub(ChatSession, 'findOneAndUpdate')
        const req = createMockRequest({ visibility }, agentRoute)
        expect(req.params.agentKey).to.equal(AGENT_KEY)

        const res = createMockResponse()
        const next = sinon.stub()
        await setConversationProjectVisibility(req, res as unknown as Response, next as unknown as NextFunction)

        const error = refusalOf(next)
        expect(error).to.be.instanceOf(ForbiddenError)
        expect((error as ForbiddenError).message).to.equal(AGENT_CHAT_NOT_IN_PROJECT_MESSAGE)
        expect(update.called).to.equal(false)
      })
    }

    it('leaves a plain chat in a project free to change its visibility', async () => {
      sinon.stub(ChatSession, 'findOne').resolves(
        sessionDoc({ _id: CONVERSATION_ID, projectId: new mongoose.Types.ObjectId(PROJECT_ID), projectVisibility: 'private' }) as never,
      )
      const update = sinon.stub(ChatSession, 'findOneAndUpdate').resolves(
        sessionDoc({ _id: CONVERSATION_ID, projectVisibility: 'project' }),
      )

      const res = createMockResponse()
      const next = sinon.stub()
      await setConversationProjectVisibility(
        createMockRequest({ visibility: 'project' }),
        res as unknown as Response,
        next as unknown as NextFunction,
      )

      expect(next.called).to.equal(false)
      expect(update.calledOnce).to.equal(true)
      expect(res.json.firstCall.args[0]).to.deep.equal({ conversationId: CONVERSATION_ID, projectVisibility: 'project' })
    })
  })
})

describe('setConversationProject on an archived project', () => {
  beforeEach(() => {
    sinon.stub(ProjectsFeature, 'isEnabled').resolves(true)
  })
  beforeEach(() => useConversationExtensions({ acl: testAcl }))
  afterEach(() => useConversationExtensions(undefined))
  afterEach(() => {
    sinon.restore()
  })

  it('passes the 409 on and logs nothing itself: the error middleware writes its one WARNING line', async () => {
    const projectObjectId = new mongoose.Types.ObjectId(PROJECT_ID)
    const access: ProjectAccess = {
      role: 'owner',
      project: { _id: projectObjectId, isArchived: true } as unknown as IProjectDocument,
    }
    sinon.stub(ChatSession, 'findOne').resolves({ _id: CONVERSATION_ID } as never)
    sinon.stub(ProjectService, 'assertAccess').resolves(access)
    const update = sinon.stub(ChatSession, 'findOneAndUpdate')
    const records = captureLogRecords()
    const requestId = newRequestId('archived-link')

    const next = sinon.stub()
    await inRequestContext(requestId, () =>
      setConversationProject(
        createMockRequest({ projectId: PROJECT_ID }),
        createMockResponse() as unknown as Response,
        next as unknown as NextFunction,
      ),
    )

    expect(update.called).to.equal(false)
    expect(next.calledOnce).to.equal(true)
    expect(next.firstCall.args[0]).to.be.instanceOf(ConflictError)
    expect(recordsOf(records, requestId).map((r) => `${r.level} ${r.message}`)).to.deep.equal([])
  })
})
