import { withOwnerGrant } from '../helpers/conversation-grant'
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import * as controller from '../../../../src/modules/enterprise_search/controller/es_controller'
import {
  configureCitationTriggers,
  resetCitationTriggers,
} from '../../../../src/modules/enterprise_search/services/citation-verification-triggers'
import type { CitationVerificationWriter } from '../../../../src/libs/repositories/citation-verification'
import { FakeSSEResponse, InMemoryChatStore, oid, settle } from './chat-test-harness'
import { inRequestOrg } from '../../../helpers/request-org-context'

/**
 * MEM-V2-CIT-3b: a viewed conversation's answer citations are checked after the page is served. The verifier here
 * never answers: the page still answers on its normal path, and the check has started. A handler that awaited the
 * check would never answer, and this test would time out.
 */

const ORG = oid()
const OWNER = oid()
const AGENT_KEY = 'agent-1'
const appConfig = { aiBackend: 'http://ai.test', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' } as never

const noRows: CitationVerificationWriter = {
  getVerifications: async () => new Map(),
  recordVerification: async () => true,
  listVerifications: async () => [],
  deleteVerifications: async () => 0,
}

describe('MEM-V2-CIT-3b: a viewed conversation answers before its citations are checked', () => {
  let asked: string[]

  beforeEach(() => {
    asked = []
    configureCitationTriggers({
      verifier: {
        verify: (_org, citations) => {
          asked.push(...citations.map((c) => c.citationId))
          return new Promise(() => undefined)
        },
      },
      writer: () => noRows,
      harnessOn: async () => true,
      memoryOn: async () => true,
    })
  })
  afterEach(() => {
    sinon.restore()
    resetCitationTriggers()
  })

  for (const agentKey of [undefined, AGENT_KEY]) {
    it(`${agentKey ? 'an agent conversation' : 'a conversation'}: the page answers while the check is still pending`, async () => {
      const store = new InMemoryChatStore()
      store.install()
      const session = store.addSession({
        orgId: ORG, userId: OWNER, initiator: OWNER, ...(agentKey ? { sessionType: 'agent', agentKey } : {}),
      })
      const citation = store.addCitation({
        content: 'c', chunkIndex: 0, citationType: 'vectordb|document',
        metadata: { orgId: ORG, recordId: 'rec-1', recordName: 'r', mimeType: 'text/plain', origin: 'UPLOAD' },
      })
      store.addMessage(session, { messageType: 'user_query', content: 'q' })
      store.addMessage(session, { messageType: 'bot_response', content: 'a', citations: [{ citationId: citation._id }] })

      const res = new FakeSSEResponse()
      const next = sinon.stub()
      const req = withOwnerGrant({
        headers: {}, params: { conversationId: String(session._id), ...(agentKey ? { agentKey } : {}) }, query: {}, body: {},
        user: { userId: OWNER, orgId: ORG }, context: {},
      })
      const handler = agentKey ? controller.getAgentConversationById(appConfig) : controller.getConversationById(appConfig)
      await inRequestOrg(handler)(req as never, res as never, next as never)
      await settle()

      expect(next.called, `handler failed: ${String(next.firstCall?.args[0])}`).to.equal(false)
      expect((res.jsonBody as { conversation?: unknown }).conversation).to.not.equal(undefined)
      expect(asked).to.deep.equal([String(citation._id)])
    })
  }
})
