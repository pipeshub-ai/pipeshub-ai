import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import {
  getAgentConversationById,
  getConversationById,
} from '../../../../src/modules/enterprise_search/controller/es_controller'
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema'
import { ChatSessionMessage } from '../../../../src/modules/enterprise_search/schema/chat.session.message.schema'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'
import { ProjectService } from '../../../../src/modules/projects/services/project.service'
import { Users } from '../../../../src/modules/user_management/schema/users.schema'
import { behindGuard, realGuards } from '../helpers/guarded-chat'

const OWNER = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const ORG = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const SESSION = 'dddddddddddddddddddddddd'

const appConfig: any = {
  aiBackend: 'http://localhost:8000',
  jwtSecret: 'test-jwt-secret',
  scopedJwtSecret: 'test-scoped-secret',
}

type Handler = (req: never, res: never, next: never) => Promise<unknown>

const chain = (value: unknown): any => {
  const q: any = {}
  for (const m of ['select', 'sort', 'skip', 'limit', 'populate', 'lean', 'session']) q[m] = sinon.stub().returns(q)
  q.exec = sinon.stub().resolves(value)
  q.then = (ok: (v: unknown) => unknown, bad?: (e: unknown) => unknown) => Promise.resolve(value).then(ok, bad)
  return q
}

/** A private copy as it is stored: the stand-in for another person's turn has the time of the copy, the rest the original's. */
const COPIED_AT = new Date('2024-03-01T00:00:00Z')
const rows = [
  { messageType: 'user_query', content: 'first question', createdAt: new Date('2024-01-01T00:00:00Z'), copied: true },
  { messageType: 'user_query', content: 'stand-in question', createdAt: COPIED_AT, foreignTurn: true },
  { messageType: 'bot_response', content: 'stand-in answer', createdAt: COPIED_AT, foreignTurn: true },
  { messageType: 'user_query', content: 'later question', createdAt: new Date('2024-01-03T00:00:00Z'), copied: true },
].map((row, i) => ({ _id: `${i + 1}`.repeat(24), sessionId: SESSION, orgId: ORG, seq: i + 1, ...row }))

describe('a chat\'s page: its messages in the order they are stored', () => {
  afterEach(() => sinon.restore())

  const pages = [
    { name: 'chat', kind: {}, guard: 'chat', handler: () => getConversationById(appConfig) },
    { name: 'agent chat', kind: { agentKey: 'agent-1' }, guard: 'agent', handler: () => getAgentConversationById(appConfig) },
  ] as const
  for (const { name, kind, guard, handler } of pages) {
    for (const query of [{}, { sortBy: 'createdAt', sortOrder: 'desc' }]) {
      it(`${name}, ${'sortBy' in query ? 'sorted by time' : 'no order asked'}: a copy's stand-ins stay between the turns they stand between`, async () => {
        sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: {}, msg: '' } as any)
        sinon.stub(ProjectService, 'getAccessibleProjectIds').resolves([])
        sinon.stub(ProjectService, 'orgHasTeamMembers').resolves(false)
        sinon.stub(Users, 'find').returns(chain([]))
        sinon.stub(ChatSession, 'findOne').returns(
          chain({ _id: SESSION, orgId: ORG, userId: OWNER, ...kind, title: 't', initiator: OWNER, isShared: false, sharedWith: [], status: 'complete' }),
        )
        sinon.stub(ChatSession, 'find').returns(chain([]))
        sinon.stub(ChatSessionMessage, 'countDocuments').resolves(rows.length)
        sinon.stub(ChatSessionMessage, 'find').returns(chain(rows.map((row) => ({ ...row }))))

        const res: any = { status: sinon.stub(), json: sinon.stub() }
        res.status.returns(res)
        const next = sinon.stub()
        const req: any = {
          headers: { authorization: 'Bearer t' },
          body: {},
          params: { conversationId: SESSION, agentKey: 'agent-1' },
          query,
          user: { userId: OWNER, orgId: ORG },
          context: { requestId: 'r' },
          on: sinon.stub(),
        }
        await (behindGuard(realGuards(), 'read', handler() as Handler, guard) as any)(req, res, next)

        sinon.assert.notCalled(next)
        const { messages } = res.json.firstCall.args[0].conversation
        expect(messages.map((m: { content: string }) => m.content)).to.deep.equal(rows.map((row) => row.content))
      })
    }
  }
})
