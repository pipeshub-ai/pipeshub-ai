import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import mongoose from 'mongoose'
import { NextFunction, Response } from 'express'
import {
  setConversationProject as setConversationProjectHandler,
  setConversationProjectVisibility as setVisibilityHandler,
} from '../../../../src/modules/enterprise_search/controller/es_controller'
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema'
import { ProjectsFeature } from '../../../../src/modules/projects/utils/projects-feature'
import { ProjectService } from '../../../../src/modules/projects/services/project.service'
import { AuthenticatedUserRequest } from '../../../../src/libs/middlewares/types'
import { withOwnerGrant } from '../helpers/conversation-grant'
import { ProjectAccess } from '../../../../src/modules/projects/types/project.interfaces'
import { testAcl } from '../helpers/test-extensions'
import { useConversationExtensions } from '../../../../src/modules/enterprise_search/services/conversation/conversation-extensions'
import { inRequestOrg } from '../../../helpers/request-org-context'
import { NotificationContainer } from '../../../../src/modules/notification/container/notification.container'
import {
  CHAT_SECTION_CHANGED_EVENT,
  useChatReaders,
} from '../../../../src/modules/enterprise_search/utils/chat-section-change'

/**
 * Moving a chat into a project, out of one, or from one to another changes which sidebar lists it: the project's
 * rails and the main rail's Your chats (the owner's) or Shared (the people it is shared with). Once the move is
 * saved, the owner and the people it is shared with who can still read it are told, once per project it left or
 * joined, with ids only.
 */
const setConversationProject = inRequestOrg(setConversationProjectHandler)
const setConversationProjectVisibility = inRequestOrg(setVisibilityHandler)

const OWNER = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const ORG = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const CHAT = 'cccccccccccccccccccccccc'
const P = 'dddddddddddddddddddddddd'
const Q = 'eeeeeeeeeeeeeeeeeeeeeeee'
const ANN = 'a1a1a1a1a1a1a1a1a1a1a1a1'
const BOB = 'b1b1b1b1b1b1b1b1b1b1b1b1'

type SessionDoc = Awaited<ReturnType<typeof ChatSession.findOneAndUpdate>>
const doc = (fields: Record<string, unknown>) => fields as unknown as SessionDoc
const oid = (id: string) => new mongoose.Types.ObjectId(id)

function request(projectId: string | null): AuthenticatedUserRequest {
  const req: Partial<AuthenticatedUserRequest> = {
    headers: {},
    body: { projectId },
    params: { conversationId: CHAT },
    query: {},
    user: { userId: OWNER, orgId: ORG },
  }
  return withOwnerGrant(req) as AuthenticatedUserRequest
}

function response() {
  const res = { status: sinon.stub(), json: sinon.stub() }
  res.status.returns(res)
  res.json.returns(res)
  return res
}

/** The chat as stored before and after the move, shared with Ann and Bob. */
function stored(before: string | undefined, after: string | undefined) {
  const shared = { isShared: true, sharedWith: [{ userId: ANN, accessLevel: 'read' }, { userId: BOB, accessLevel: 'read' }] }
  const row = (projectId: string | undefined) =>
    doc({ _id: CHAT, orgId: ORG, userId: OWNER, initiator: OWNER, title: 'Secret plan', ...shared, ...(projectId && { projectId: oid(projectId), projectVisibility: 'private' }) })
  sinon.stub(ChatSession, 'findOne').resolves(row(before) as never)
  return sinon.stub(ChatSession, 'findOneAndUpdate').resolves(after === 'fail' ? null : row(after))
}

describe('moving a chat into or out of a project tells the sidebars it changes', () => {
  let emitted: Array<{ room: string; event: string; data: unknown }>
  let asked: Array<readonly string[]>

  beforeEach(() => {
    sinon.stub(ProjectsFeature, 'isEnabled').resolves(true)
    useConversationExtensions({ acl: testAcl })
    emitted = []
    asked = []
    sinon.stub(NotificationContainer, 'getNotificationService').returns({
      emitToRoom: (room: string, event: string, data: unknown) => {
        emitted.push({ room, event, data })
        return true
      },
    } as never)
    // The read check: Bob can no longer read the chat (an archived agent chat's row, say); Ann can.
    useChatReaders(async (_chat, userIds) => {
      asked.push(userIds)
      return userIds.filter((id) => id !== BOB)
    })
    sinon.stub(ProjectService, 'touchActivity').resolves()
    sinon.stub(ProjectService, 'assertAccess').callsFake(async (_org, _user, projectId) => ({
      role: 'owner',
      project: { _id: oid(projectId) } as unknown as ProjectAccess['project'],
    }) as ProjectAccess)
  })
  afterEach(() => {
    useChatReaders(undefined)
    useConversationExtensions(undefined)
    sinon.restore()
  })

  const move = async (to: string | null) => {
    const res = response()
    const next = sinon.stub()
    await setConversationProject(request(to), res as unknown as Response, next as unknown as NextFunction)
    return { res, failure: next.firstCall?.args[0] }
  }
  const told = (projectId: string) =>
    emitted
      .filter((e) => e.event === CHAT_SECTION_CHANGED_EVENT && (e.data as { projectId: string }).projectId === projectId)
      .map((e) => e.room)
      .sort()

  it('into a project: the owner and the people who can still read it, with that project, ids only', async () => {
    stored(undefined, P)
    const { res } = await move(P)
    expect(res.status.calledWith(200)).to.equal(true)
    expect(told(P)).to.deep.equal([ANN, OWNER].sort())
    expect(emitted).to.have.length(2)
    for (const e of emitted) expect(e.data).to.deep.equal({ conversationId: CHAT, projectId: P })
    expect(JSON.stringify(emitted)).to.not.include('Secret')
    // One check for the owner and everyone the chat is shared with.
    expect(asked).to.deep.equal([[OWNER, ANN, BOB]])
  })

  it('an owner the check does not let read the chat is not told of the move', async () => {
    useChatReaders(async (_chat, userIds) => {
      asked.push(userIds)
      return userIds.filter((id) => id === ANN)
    })
    stored(P, Q)
    await move(Q)
    expect(told(P)).to.deep.equal([ANN])
    expect(told(Q)).to.deep.equal([ANN])
    expect(asked).to.deep.equal([[OWNER, ANN, BOB]])
  })

  it('out of a project: the same people, with the project it left', async () => {
    stored(P, undefined)
    await move(null)
    expect(told(P)).to.deep.equal([ANN, OWNER].sort())
    expect(emitted).to.have.length(2)
    expect(asked).to.have.length(1)
  })

  it('from one project to another: both projects, one check', async () => {
    stored(P, Q)
    await move(Q)
    expect(told(P)).to.deep.equal([ANN, OWNER].sort())
    expect(told(Q)).to.deep.equal([ANN, OWNER].sort())
    expect(emitted).to.have.length(4)
    expect(asked).to.have.length(1)
  })

  it('linked again to the project it is in, or unlinked when in none: nobody, and nothing asked', async () => {
    stored(P, P)
    await move(P)
    sinon.restore()
    sinon.stub(ProjectsFeature, 'isEnabled').resolves(true)
    sinon.stub(NotificationContainer, 'getNotificationService').returns({
      emitToRoom: (room: string, event: string, data: unknown) => emitted.push({ room, event, data }) > 0,
    } as never)
    stored(undefined, undefined)
    await move(null)
    expect(emitted).to.deep.equal([])
    expect(asked).to.deep.equal([])
  })

  for (const ownerReads of [true, false]) {
    it(`making a project chat readable by the project tells its owner ${ownerReads ? 'once the read check admits them' : 'nothing when the read check does not admit them'}`, async () => {
      useChatReaders(async (_chat, userIds) => {
        asked.push(userIds)
        return userIds.filter((id) => ownerReads || id !== OWNER)
      })
      stored(P, P)
      const req = withOwnerGrant({ headers: {}, body: { visibility: 'project' }, params: { conversationId: CHAT }, query: {}, user: { userId: OWNER, orgId: ORG } } as Partial<AuthenticatedUserRequest>)
      const res = response()
      const next = sinon.stub()
      await setConversationProjectVisibility(req as AuthenticatedUserRequest, res as unknown as Response, next as unknown as NextFunction)
      expect(next.called, String(next.firstCall?.args[0])).to.equal(false)
      expect(res.status.calledWith(200)).to.equal(true)
      expect(asked).to.deep.equal([[OWNER]])
      expect(told(P)).to.deep.equal(ownerReads ? [OWNER] : [])
    })
  }

  it('a move that is not saved tells nobody', async () => {
    stored(P, 'fail')
    const { failure } = await move(null)
    expect(failure, 'the move failed').to.not.equal(undefined)
    expect(emitted).to.deep.equal([])
    expect(asked).to.deep.equal([])
  })
})
