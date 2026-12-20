import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import mongoose from 'mongoose'
import { NextFunction, Response } from 'express'
import { setConversationProject as setConversationProjectHandler } from '../../../../src/modules/enterprise_search/controller/es_controller'
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema'
import { ProjectsFeature } from '../../../../src/modules/projects/utils/projects-feature'
import { ProjectService } from '../../../../src/modules/projects/services/project.service'
import { AuthenticatedUserRequest } from '../../../../src/libs/middlewares/types'
import { withOwnerGrant } from '../helpers/conversation-grant'
import { IProjectDocument, ProjectAccess } from '../../../../src/modules/projects/types/project.interfaces'
import { testAcl } from '../helpers/test-extensions'
import { useConversationExtensions } from '../../../../src/modules/enterprise_search/services/conversation/conversation-extensions'
import { inRequestOrg } from '../../../helpers/request-org-context'
import { getProjectRepository } from '../../../../src/libs/repositories/project'
import { ProjectDto } from '../../../../src/modules/projects/types/project.interfaces'

const setConversationProject = inRequestOrg(setConversationProjectHandler)

const USER_ID = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const ORG_ID = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const CONVERSATION_ID = 'cccccccccccccccccccccccc'
const PROJECT_ID = 'dddddddddddddddddddddddd'

type SessionDoc = Awaited<ReturnType<typeof ChatSession.findOneAndUpdate>>

interface MockResponse {
  status: sinon.SinonStub
  json: sinon.SinonStub
}

function createMockRequest(body: Record<string, unknown>): AuthenticatedUserRequest {
  const req: Partial<AuthenticatedUserRequest> = {
    headers: {},
    body,
    params: { conversationId: CONVERSATION_ID },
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

describe('setConversationProject: a move keeps the chat\'s visibility', () => {
  beforeEach(() => {
    // The flag is read from the worker's settings store, which an earlier test file may have connected.
    sinon.stub(ProjectsFeature, 'isEnabled').resolves(true)
  })
  beforeEach(() => useConversationExtensions({ acl: testAcl }))
  afterEach(() => useConversationExtensions(undefined))

  afterEach(() => {
    sinon.restore()
  })

  const OTHER_PROJECT_ID = 'eeeeeeeeeeeeeeeeeeeeeeee'
  const OTHER_ORG_ID = 'ffffffffffffffffffffffff'

  type CurrentProject = 'live' | 'archived' | 'gone' | 'other-org'

  /**
   * Moves a chat stored with `stored` into a project whose new chats default to `chatSharing`; the stored write.
   * `current` is what the project store holds for the chat's current project.
   */
  const move = async (
    stored: Record<string, unknown>,
    chatSharing: 'members' | 'private',
    current: CurrentProject = 'live',
  ) => {
    const projectObjectId = new mongoose.Types.ObjectId(PROJECT_ID)
    const access: ProjectAccess = {
      role: 'owner',
      project: { _id: projectObjectId, chatSharing } as unknown as IProjectDocument,
    }
    sinon.stub(ChatSession, 'findOne').resolves(sessionDoc({ _id: CONVERSATION_ID, ...stored }))
    const assertAccess = sinon.stub(ProjectService, 'assertAccess').resolves(access)
    sinon.stub(ProjectService, 'touchActivity').resolves()
    const currentProject = {
      _id: OTHER_PROJECT_ID,
      orgId: current === 'other-org' ? OTHER_ORG_ID : ORG_ID,
      isArchived: current === 'archived',
    } as unknown as ProjectDto
    sinon.stub(getProjectRepository(), 'getLive').callsFake(async (id: string) =>
      id === OTHER_PROJECT_ID && current !== 'gone' ? currentProject : null)
    const update = sinon.stub(ChatSession, 'findOneAndUpdate').callsFake(((_filter: unknown, doc: { $set: Record<string, unknown> }) =>
      Promise.resolve(sessionDoc({ _id: CONVERSATION_ID, ...doc.$set }))) as never)

    const res = createMockResponse()
    const next = sinon.stub()
    await setConversationProject(
      createMockRequest({ projectId: PROJECT_ID }),
      res as unknown as Response,
      next as unknown as NextFunction,
    )

    expect(next.called, 'no error').to.equal(false)
    // The move read the target project, so its default for new chats was there to be used.
    expect(assertAccess.calledOnce).to.equal(true)
    expect(update.calledOnce).to.equal(true)
    const doc = update.firstCall.args[1] as { $set: Record<string, unknown>; $inc?: unknown }
    return { stored: doc.$set.projectVisibility, answered: res.json.firstCall.args[0].projectVisibility, doc }
  }

  it('keeps a chat in no project private when it moves into a project whose new chats are shared', async () => {
    const { stored, answered } = await move({}, 'members')
    expect(stored).to.equal('private')
    expect(answered).to.equal('private')
  })

  it('keeps a private chat private when it moves into a project whose new chats are shared', async () => {
    const { stored, answered } = await move(
      { projectId: new mongoose.Types.ObjectId(OTHER_PROJECT_ID), projectVisibility: 'private' },
      'members',
    )
    expect(stored).to.equal('private')
    expect(answered).to.equal('private')
  })

  it('keeps a chat visible to its project visible when it moves into a project whose new chats are private', async () => {
    const { stored } = await move(
      { projectId: new mongoose.Types.ObjectId(OTHER_PROJECT_ID), projectVisibility: 'project' },
      'private',
    )
    expect(stored).to.equal('project')
  })

  it('keeps a chat visible to its project visible when it moves into a project whose new chats are shared', async () => {
    const { stored } = await move(
      { projectId: new mongoose.Types.ObjectId(OTHER_PROJECT_ID), projectVisibility: 'project' },
      'members',
    )
    expect(stored).to.equal('project')
  })

  it('reads a chat in a project with no stored visibility as private', async () => {
    const { stored } = await move({ projectId: new mongoose.Types.ObjectId(OTHER_PROJECT_ID) }, 'members')
    expect(stored).to.equal('private')
  })

  it('reads a visibility left on a chat in no project as private', async () => {
    const { stored } = await move({ projectVisibility: 'project' }, 'members')
    expect(stored).to.equal('private')
  })

  it('keeps a chat visible to its project visible when that project is archived, whose members still read it', async () => {
    const { stored } = await move(
      { projectId: new mongoose.Types.ObjectId(OTHER_PROJECT_ID), projectVisibility: 'project' },
      'members',
      'archived',
    )
    expect(stored).to.equal('project')
  })

  it('moves a chat marked visible to a project that is gone in as private', async () => {
    const { stored, answered } = await move(
      { projectId: new mongoose.Types.ObjectId(OTHER_PROJECT_ID), projectVisibility: 'project' },
      'members',
      'gone',
    )
    expect(stored).to.equal('private')
    expect(answered).to.equal('private')
  })

  it('moves a chat marked visible to another org\'s project in as private', async () => {
    const { stored } = await move(
      { projectId: new mongoose.Types.ObjectId(OTHER_PROJECT_ID), projectVisibility: 'project' },
      'members',
      'other-org',
    )
    expect(stored).to.equal('private')
  })

  describe('with no access policy (the link alone is written)', () => {
    beforeEach(() => useConversationExtensions(undefined))

    it('keeps a chat in no project private when it moves into a project whose new chats are shared', async () => {
      const { stored, answered, doc } = await move({}, 'members')
      // The plain link write: no access-version bump, so this is not the access policy's update.
      expect(doc.$inc).to.equal(undefined)
      expect(stored).to.equal('private')
      expect(answered).to.equal('private')
    })

    it('keeps a chat visible to its live project visible', async () => {
      const { stored, doc } = await move(
        { projectId: new mongoose.Types.ObjectId(OTHER_PROJECT_ID), projectVisibility: 'project' },
        'private',
      )
      expect(doc.$inc).to.equal(undefined)
      expect(stored).to.equal('project')
    })

    it('moves a chat marked visible to a project that is gone in as private', async () => {
      const { stored } = await move(
        { projectId: new mongoose.Types.ObjectId(OTHER_PROJECT_ID), projectVisibility: 'project' },
        'members',
        'gone',
      )
      expect(stored).to.equal('private')
    })
  })
})
