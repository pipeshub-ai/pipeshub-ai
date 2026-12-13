import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import * as controller from '../../../../src/modules/enterprise_search/controller/es_controller'
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema'
import {
  SemanticSearchRepository,
  setSemanticSearchRepository,
} from '../../../../src/libs/repositories/semantic-search'
import { ConflictError, NotFoundError } from '../../../../src/libs/errors/http.errors'
import { withOwnerGrant } from '../helpers/conversation-grant'
import { FakeSSEResponse, oid } from './chat-test-harness'
import { asRequestUser } from '../../../helpers/request-org-context'

// Archiving what is already archived, or unarchiving what is not, conflicts with
// the target's state: 409 with the same words, never a 400 (API1-P9 B9 ES-5).

type Handler = (req: never, res: never, next: never) => Promise<unknown>

const USER = String(oid())
const ORG = String(oid())
const ID = String(oid())

const request = (): never =>
  withOwnerGrant({
    headers: {},
    params: { conversationId: ID, searchId: ID, agentKey: 'agent-1' },
    query: {},
    body: {},
    user: { userId: USER, orgId: ORG },
    context: { requestId: 'req-archive-state' },
  }) as never

const refusalOf = async (handler: Handler): Promise<unknown> => {
  const next = sinon.stub()
  // Behind the auth middleware, in the org of `req.user`.
  await asRequestUser({ orgId: ORG, userId: USER }, () => handler(request(), new FakeSSEResponse() as never, next as never))
  expect(next.calledOnce, 'the handler passes one error on').to.equal(true)
  return next.firstCall.args[0]
}

describe('archive and unarchive of a conversation or search already in that state', () => {
  let stored: { isArchived: boolean } | null

  beforeEach(() => {
    stored = null
    sinon.stub(ChatSession, 'findOne').callsFake((() =>
      Promise.resolve(stored && { _id: ID, userId: USER, orgId: ORG, ...stored })) as never)
    // As both stores do: a read by id sees live searches by default, archived ones with `archived: true`, both with 'any'.
    setSemanticSearchRepository({
      findVisible: async (_org: string, _viewer: string, _id: string, opts: { archived?: boolean | 'any' } = {}) =>
        stored && (opts.archived === 'any' || stored.isArchived === (opts.archived ?? false))
          ? { _id: ID, ...stored }
          : null,
    } as unknown as SemanticSearchRepository)
  })

  afterEach(() => {
    setSemanticSearchRepository()
    sinon.restore()
  })

  const rows: Array<[string, Handler, boolean, string]> = [
    ['archiveConversation', controller.archiveConversation as Handler, true, 'Conversation already archived'],
    ['unarchiveConversation', controller.unarchiveConversation as Handler, false, 'Conversation is not archived'],
    ['archiveSearch', controller.archiveSearch as Handler, true, 'Search already archived'],
    ['unarchiveSearch', controller.unarchiveSearch as Handler, false, 'Search is not archived'],
    ['archiveAgentConversation', controller.archiveAgentConversation as Handler, true, 'Agent conversation already archived'],
    ['unarchiveAgentConversation', controller.unarchiveAgentConversation as Handler, false, 'Agent conversation is not archived'],
  ]

  for (const [name, handler, isArchived, words] of rows) {
    it(`${name} answers 409 "${words}"`, async () => {
      stored = { isArchived }
      const error = await refusalOf(handler)
      expect(error).to.be.instanceOf(ConflictError)
      expect(error).to.include({ statusCode: 409, message: words })
    })

    it(`${name} still answers 404 for a target that is not there`, async () => {
      expect(await refusalOf(handler)).to.be.instanceOf(NotFoundError)
    })
  }
})
