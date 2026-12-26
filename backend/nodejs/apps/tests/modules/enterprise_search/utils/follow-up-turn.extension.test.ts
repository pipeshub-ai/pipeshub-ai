import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { InMemoryChatStore } from '../controller/chat-test-harness'
import { ORG, OWNER, seedConversation } from '../controller/streaming-flows'
import { withOwnerGrant } from '../helpers/conversation-grant'
import { appendFollowUpQuery } from '../../../../src/modules/enterprise_search/utils/follow-up-turn'
import { useConversationExtensions } from '../../../../src/modules/enterprise_search/services/conversation/conversation-extensions'
import { defaultTurnExtension } from '../../../../src/modules/enterprise_search/services/conversation/turn/default-turn-extension'

/**
 * A follow-up is appended by the installed turn extension, and the card reply's ids are checked against the
 * conversation's saved cards before that extension sees the body.
 */
const CARD = {
  messageType: 'tool_call',
  content: '',
  tools: [{ toolName: 'internaltools__ask_user_question', toolResult: { questions: [{ uuid: 'q-1', question: 'Which?', options: [{ id: 'opt-a', label: 'A' }] }] } }],
}

const append = async (answers: unknown) => {
  sinon.restore()
  const store = new InMemoryChatStore()
  store.install()
  const { session } = seedConversation(store, false)
  store.addMessage(session, CARD)
  const seen: unknown[] = []
  const appendFollowUp = sinon.stub().callsFake(async (input: { body: { answers?: unknown } }) => {
    seen.push(structuredClone(input.body.answers))
    return { marker: 'from-extension' }
  })
  useConversationExtensions({ turns: { ...defaultTurnExtension, appendFollowUp } })
  const req = withOwnerGrant({ params: { conversationId: String(session._id) }, user: { userId: OWNER, orgId: ORG }, body: {} })
  const out = await appendFollowUpQuery({
    req, target: { kind: 'chat' }, userId: OWNER, orgId: ORG,
    body: { query: 'User selections:\n1. "Which?" → A', answers }, attachments: [], gate: {},
  } as never)
  return { out, seen, appendFollowUp }
}

describe('appendFollowUpQuery: the installed turn extension appends, after the card reply check', () => {
  afterEach(() => {
    useConversationExtensions(undefined)
    sinon.restore()
  })

  it('the installed extension is the one that appends, once', async () => {
    const { out, appendFollowUp } = await append([{ questionUuid: 'q-1', optionIds: ['opt-a'] }])
    expect(appendFollowUp.calledOnce).to.equal(true)
    expect(out).to.deep.equal({ marker: 'from-extension' })
  })

  it('the extension sees checked ids, and never one the saved card does not offer', async () => {
    expect((await append([{ questionUuid: 'q-1', optionIds: ['opt-a'] }])).seen).to.deep.equal([[{ questionUuid: 'q-1', optionIds: ['opt-a'] }]])
    expect((await append([{ questionUuid: 'q-1', optionIds: ['opt-forged'] }])).seen).to.deep.equal([undefined])
    expect((await append([{ questionUuid: 'q-other', optionIds: ['opt-a'] }])).seen).to.deep.equal([undefined])
  })
})
