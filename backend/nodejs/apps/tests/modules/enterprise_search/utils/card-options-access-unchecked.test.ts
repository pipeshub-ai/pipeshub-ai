import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import {
  ACCESS_UNCHECKED,
  NO_RECORD_OPTIONS,
  recordOptionsReadableBy,
  storedCardForm,
  withReadableCardOptions,
} from '../../../../src/libs/utils/card-options-access'
import {
  CARD_ACCESS_UNCHECKED_TEXT,
  createCardTurn,
} from '../../../../src/integrations/slack-bot/src/utils/ask-user-card-source'
import {
  cardAccessUnchecked,
  newReadable,
  redactConversationFor,
} from '../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { accessCheckBreakers } from '../../../../src/modules/enterprise_search/utils/access-check-breaker'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'
import { AuthTokenService } from '../../../../src/libs/services/authtoken.service'
import { Logger } from '../../../../src/libs/services/logger.service'

/**
 * A card option that names a record is hidden when the reader's access check refuses it and when the check gets no
 * answer. The two are told apart: an outage is said (`recordAccessUnchecked`, one fixed line), a refusal is not, and an
 * unchecked answer is never kept, so the next read shows the options once the check answers again.
 */
const appConfig: any = { aiBackend: 'http://ai.invalid', jwtSecret: 'test-jwt', scopedJwtSecret: 'test-scoped' }
const ALICE = 'a1a1a1a1a1a1a1a1a1a1a1a1'
const ORG = 'c3c3c3c3c3c3c3c3c3c3c3c3'

type Service = 'up' | 'down'
let service: Service = 'up'
let acl = new Set<string>()
let asked = 0

const install = () => {
  sinon.stub(AuthTokenService.prototype, 'generateScopedToken').returns('tok')
  sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
    asked += 1
    if (service === 'down') throw new Error('connect ECONNREFUSED')
    const body = typeof this.body === 'string' ? JSON.parse(this.body) : this.body
    const accessible = (body.recordIds as string[]).filter((r) => acl.has(r))
    return { statusCode: 200, data: { accessible, accessibleUrls: [], unmatchedUrls: [], names: {} }, msg: '' } as any
  })
}

const card = (uuid: string, ids: string[]) =>
  storedCardForm({
    name: 'ask_user_question',
    questions: [
      {
        uuid,
        question: 'Several documents match. Which one should I use?',
        options: ids.map((r, i) => ({ id: `${uuid}-o${i + 1}`, label: `Option ${i + 1}`, recordId: r })),
      },
    ],
  }) as Record<string, unknown>

const rows = () => [
  { _id: 'm1', messageType: 'user_query', content: 'Find the memo', senderId: ALICE },
  {
    _id: 'm2',
    messageType: 'tool_call',
    content: '',
    senderId: ALICE,
    tools: [{ toolName: 'ask_user_question', toolResult: card('q-now', ['rec-a', 'rec-b']) }],
  },
]

const endOfTurn = () =>
  redactConversationFor(appConfig, { userId: ALICE, orgId: ORG }, { _id: 'c1', initiator: ALICE, messages: rows() }) as Promise<
    Record<string, unknown> & { messages: any[] }
  >

const optionIds = (conv: { messages: any[] }): string[] =>
  conv.messages.flatMap((m) =>
    (m.tools ?? []).flatMap((t: any) => {
      const result = typeof t.toolResult === 'string' ? JSON.parse(t.toolResult) : t.toolResult
      return (result?.questions ?? []).flatMap((q: any) => q.options.map((o: any) => o.id))
    }),
  )

describe('card options: an access check with no answer is said, a refusal is not', () => {
  beforeEach(() => {
    service = 'up'
    acl = new Set()
    asked = 0
    accessCheckBreakers.reset()
    install()
  })
  afterEach(() => {
    sinon.restore()
    accessCheckBreakers.reset()
  })

  it('an outage hides every option and the conversation says some could not be checked', async () => {
    service = 'down'
    acl = new Set(['rec-a', 'rec-b'])
    const conv = await endOfTurn()
    expect(optionIds(conv)).to.deep.equal([])
    expect(conv.recordAccessUnchecked).to.equal(true)
    // The card is kept as the fact that it could not be checked: no question, no option, no record.
    const kept = conv.messages[1].tools[0].toolResult
    const cardShown = typeof kept === 'string' ? JSON.parse(kept) : kept
    expect(cardShown[ACCESS_UNCHECKED]).to.equal(true)
    expect(cardShown.questions).to.deep.equal([])
    expect(JSON.stringify(conv)).to.not.match(/rec-a|rec-b|q-now/)
  })

  it('a refusal hides the options and says nothing', async () => {
    acl = new Set()
    const conv = await endOfTurn()
    expect(optionIds(conv)).to.deep.equal([])
    expect(conv).to.not.have.property('recordAccessUnchecked')
    expect(conv.messages.some((m) => (m.tools ?? []).length > 0)).to.equal(false)
  })

  it('a reader refused one option and unchecked on none sees the other, and no line', async () => {
    acl = new Set(['rec-b'])
    const conv = await endOfTurn()
    expect(optionIds(conv)).to.deep.equal(['q-now-o2'])
    expect(conv).to.not.have.property('recordAccessUnchecked')
  })

  it('once the check answers again, the next read shows the options: nothing unchecked was kept', async () => {
    acl = new Set(['rec-a', 'rec-b'])
    service = 'down'
    const during = await endOfTurn()
    expect(during.recordAccessUnchecked).to.equal(true)
    service = 'up'
    accessCheckBreakers.reset()
    const askedBefore = asked
    const after = await endOfTurn()
    expect(asked).to.be.greaterThan(askedBefore)
    expect(optionIds(after)).to.deep.equal(['q-now-o1', 'q-now-o2'])
    expect(after).to.not.have.property('recordAccessUnchecked')
  })

  it('logs one event per response with a count, and nothing about which records', () => {
    const warn = sinon.stub(Logger.prototype, 'warn')
    const known = newReadable()
    expect(cardAccessUnchecked(known)).to.equal(false)
    expect(warn.called).to.equal(false)
    known.uncheckedCardRecords = new Set(['rec-a', 'rec-b'])
    expect(cardAccessUnchecked(known, { conversationId: 'c1' })).to.equal(true)
    expect(warn.callCount).to.equal(1)
    const [event, fields] = warn.firstCall.args as [string, Record<string, unknown>]
    expect(event).to.equal('card_options.access_unchecked')
    expect(fields).to.deep.equal({ unchecked_count: 2, conversation_id: 'c1' })
  })
})

describe('recordOptionsReadableBy: three answers', () => {
  it('reads readable, refused and unchecked apart; a throw or a stray answer is unchecked, an empty id refused', () => {
    const access = recordOptionsReadableBy((id) => {
      if (id === 'boom') throw new Error('down')
      if (id === 'odd') return 'maybe' as never
      return id === 'ok' ? 'readable' : id === 'no' ? 'refused' : 'unchecked'
    })
    expect([access.readable('ok'), access.unchecked('ok')]).to.deep.equal([true, false])
    expect([access.readable('no'), access.unchecked('no')]).to.deep.equal([false, false])
    expect([access.readable('late'), access.unchecked('late')]).to.deep.equal([false, true])
    expect([access.readable('boom'), access.unchecked('boom')]).to.deep.equal([false, true])
    expect([access.readable('odd'), access.unchecked('odd')]).to.deep.equal([false, true])
    expect([access.readable(''), access.unchecked('')]).to.deep.equal([false, false])
  })

  it('a history with no reader check is unchecked on nothing: it is told no line', () => {
    expect(NO_RECORD_OPTIONS.unchecked('rec-a')).to.equal(false)
  })

  it('a card emptied by refusals is dropped; one emptied by an outage is kept as unchecked', () => {
    const message = { messageType: 'tool_call', tools: [{ toolName: 'ask_user_question', toolResult: card('q', ['rec-a']) }] }
    expect(withReadableCardOptions(message, () => false).tools).to.deep.equal([])
    const kept = withReadableCardOptions(message, () => false, undefined, () => true).tools as any[]
    expect(kept).to.have.length(1)
    expect(kept[0].toolResult[ACCESS_UNCHECKED]).to.equal(true)
  })
})

describe('Slack posts the same line when the card was hidden by an outage', () => {
  const live = { status: 'success', toolData: card('q-now', ['rec-a']) }
  const turn = (conversation: unknown) => {
    const posted: string[] = []
    const t = createCardTurn((text) => posted.push(text), true)
    const callbacks = t.wrap({})
    t.frame(live)
    callbacks.onComplete?.(conversation as any)
    return { result: t.end(), posted }
  }

  it('an outage: the fixed line, and no option', () => {
    const { result, posted } = turn({ messages: [], recordAccessUnchecked: true })
    expect(result).to.equal('withheld')
    expect(posted).to.deep.equal([CARD_ACCESS_UNCHECKED_TEXT])
  })

  it('a refusal: nothing at all', () => {
    const { result, posted } = turn({ messages: [] })
    expect(result).to.equal('withheld')
    expect(posted).to.deep.equal([])
  })
})
