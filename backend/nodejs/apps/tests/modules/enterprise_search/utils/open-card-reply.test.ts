import { expect } from 'chai'
import sinon from 'sinon'
import { setConversationRepository } from '../../../../src/libs/repositories/conversation'
import {
  historyOpenCardReply,
  isCardReply,
  NO_RECORD_OPTIONS,
  openCardReply,
  readableHistoryToolResults,
} from '../../../../src/libs/utils/card-options-access'
import { buildAiChatRequest } from '../../../../src/modules/enterprise_search/utils/ai-chat-payload'
import { buildUserQueryMessage, formatPreviousConversations, keptCardReply } from '../../../../src/modules/enterprise_search/utils/utils'
import { shapeHarnessFields } from '../../../../src/libs/repositories/conversation/pg-schema'

/**
 * Text typed after a card answers it while the card is open, and is a request of its own once every card of the turn
 * has expired. The server decides that once, when it stores the message, and keeps the decision with it: a later read
 * of the history never compares the message with its own clock (Python's `is_open_card_reply` decides the same way).
 */

const EXPIRES = '2026-01-02T00:00:00.000Z'
const BEFORE = Date.parse('2026-01-01T00:00:00.000Z')
const AFTER = Date.parse('2026-01-03T00:00:00.000Z')
const card = (expiresAt?: unknown) => ({
  name: 'ask_user_question',
  questions: [{ uuid: 'q-1', question: 'Which region?', options: [{ id: 'eu', label: 'Europe' }] }],
  ...(expiresAt !== undefined ? { expiresAt } : {}),
})
const asked = (...cards: unknown[]) => [
  { messageType: 'bot_response', content: '', tools: cards.map((toolResult) => ({ toolName: 'ask_user_question', toolResult })) },
]

describe('text typed after a card', () => {
  it('answers the card while it is open, and is a request of its own once it has expired', () => {
    expect(openCardReply(asked(card(EXPIRES)), 'Europe', BEFORE)).to.equal(true)
    expect(openCardReply(asked(card(EXPIRES)), 'Summarise the travel policy', AFTER)).to.equal(false)
  })

  it('is open while any card of the turn is, and while an expiry is missing or cannot be read', () => {
    expect(openCardReply(asked(card(EXPIRES), card('2026-02-01T00:00:00.000Z')), 'Europe', AFTER)).to.equal(true)
    expect(openCardReply(asked(card()), 'Europe', AFTER)).to.equal(true)
    expect(openCardReply(asked(card('soon')), 'Europe', AFTER)).to.equal(true)
    expect(openCardReply(asked('A question card was shown.'), 'Europe', AFTER)).to.equal(true)
  })

  it('reads a card the answer kept only as its question call', () => {
    const rows = [{ messageType: 'bot_response', parts: [
      { type: 'tool_call', toolName: 'ask_user_question', resultPreview: JSON.stringify(card(EXPIRES)) },
    ] }]
    expect(openCardReply(rows, 'Europe', AFTER)).to.equal(false)
  })

  it('reads no card from a question call that never ran: failed, blocked or waiting for approval', () => {
    const rows = (status?: string) => [{ messageType: 'bot_response', parts: [
      { type: 'tool_call', toolName: 'ask_user_question', ...(status ? { status } : {}), resultPreview: 'Asking…' },
    ] }]
    for (const status of ['failed', 'blocked', 'awaiting_approval']) {
      expect(openCardReply(rows(status), 'Summarise the travel policy', AFTER), status).to.equal(undefined)
      expect(isCardReply({ messageType: 'user_query', content: 'Summarise the travel policy' }, rows(status)), status)
        .to.equal(false)
    }
    for (const status of [undefined, 'completed']) {
      expect(openCardReply(rows(status), 'Europe', AFTER), String(status)).to.equal(true)
      expect(isCardReply({ messageType: 'user_query', content: 'Europe' }, rows(status)), String(status)).to.equal(true)
    }
  })

  it('reads a card saved whole by that, not by a preview of it cut too short to read', () => {
    const rows = [{
      messageType: 'bot_response',
      tools: [{ toolName: 'ask_user_question', toolResult: card(EXPIRES) }],
      parts: [{ type: 'tool_call', toolName: 'ask_user_question', resultPreview: JSON.stringify(card(EXPIRES)).slice(0, 40) }],
    }]
    expect(openCardReply(rows, 'Summarise the travel policy', AFTER)).to.equal(false)
    expect(openCardReply(rows, 'Europe', BEFORE)).to.equal(true)
  })

  it('reads a card of records the run history withholds by the expiry it keeps', () => {
    const records = {
      ...card(EXPIRES),
      questions: [{ uuid: 'q-1', question: 'Which one?', options: [{ id: 'r1', label: 'Option 1', recordId: 'rec-1' }] }],
    }
    for (const result of [records, JSON.stringify(records)]) {
      const rows = readableHistoryToolResults(
        [{ tool_name: 'internaltools__ask_user_question', status: 'success', result }],
        NO_RECORD_OPTIONS,
      )
      expect(JSON.stringify(rows)).to.not.include('rec-1')
      const turns = [{ role: 'user_query', content: 'Find the plan' }, { role: 'bot_response', content: '', tool_results: rows }]
      expect(historyOpenCardReply(turns, 'Summarise the travel policy', AFTER)).to.equal(false)
      expect(historyOpenCardReply(turns, 'the second one', BEFORE)).to.equal(true)
    }
  })

  it('decides nothing for a tapped reply, an approval answer, empty text, or a turn without a card', () => {
    expect(openCardReply(asked(card(EXPIRES)), 'User selections:\n1. "Which region?" → Europe', AFTER)).to.equal(undefined)
    expect(openCardReply(asked(card(EXPIRES)), '\x1c Tool approval: allow', AFTER)).to.equal(undefined)
    expect(openCardReply(asked(card(EXPIRES)), '   ', AFTER)).to.equal(undefined)
    expect(openCardReply([{ messageType: 'bot_response', content: 'Done.' }], 'Europe', AFTER)).to.equal(undefined)
  })

  it('reads a run history: the turn the message follows is its last, and a failed question call showed no card', () => {
    const turns = (status: string) => [
      { role: 'user_query', content: 'Make the report' },
      { role: 'bot_response', content: '', tool_results: [
        { tool_name: 'internaltools__ask_user_question', status, result: JSON.stringify(card(EXPIRES)) },
      ] },
    ]
    expect(historyOpenCardReply(turns('success'), 'Summarise the travel policy', AFTER)).to.equal(false)
    expect(historyOpenCardReply(turns('success'), 'Europe', BEFORE)).to.equal(true)
    expect(historyOpenCardReply(turns('error'), 'Europe', BEFORE)).to.equal(undefined)
    expect(historyOpenCardReply([...turns('success'), { role: 'user_query', content: 'x' }], 'Europe', BEFORE)).to.equal(undefined)
    expect(historyOpenCardReply([], 'Europe', BEFORE)).to.equal(undefined)
  })

  it('keeps the decision with the message: stored, in the PostgreSQL row, in the history and in the AI request', () => {
    const stored = buildUserQueryMessage('Summarise the travel policy', undefined, 'quick', undefined, undefined, { openCardReply: false })
    expect(stored.openCardReply).to.equal(false)
    expect('openCardReply' in buildUserQueryMessage('hello')).to.equal(false)
    expect(shapeHarnessFields({ openCardReply: false })).to.deep.equal({ openCardReply: false })
    const turns = formatPreviousConversations(
      [{ messageType: 'user_query', content: 'Summarise the travel policy', openCardReply: false } as never],
    ) as Array<Record<string, unknown>>
    expect(turns[0]).to.include({ role: 'user_query', openCardReply: false })
    const context = { conversationId: 'c1', previousConversations: [], isNewConversation: false, inProject: false, measurementFrames: false }
    const { payload } = buildAiChatRequest({ kind: 'assistant' }, { query: 'x', chatMode: 'quick', openCardReply: true }, context)
    expect(payload.openCardReply).to.equal(true)
    const none = buildAiChatRequest({ kind: 'assistant' }, { query: 'x', chatMode: 'quick' }, context).payload
    expect('openCardReply' in none).to.equal(false)
  })
})

describe('option ids sent beside text typed after a card', () => {
  const IDS = [{ questionUuid: 'q-1', optionIds: ['eu'] }]
  let clock: sinon.SinonFakeTimers
  const keptAt = async (now: number, query: string) => {
    clock = sinon.useFakeTimers({ now, toFake: ['Date'] })
    setConversationRepository({
      listMessages: async () => [
        { dto: { messageType: 'user_query', content: 'Where should I travel?' } },
        { dto: asked(card(EXPIRES))[0] },
      ],
    } as never)
    return keptCardReply('507f1f77bcf86cd799439011', 'aaaaaaaaaaaaaaaaaaaaaaaa', query, IDS)
  }
  afterEach(() => {
    clock?.restore()
    setConversationRepository()
  })

  it('are a card reply\'s while the card is open', async () => {
    const kept = await keptAt(BEFORE, 'the European one')
    expect(kept.openCardReply).to.equal(true)
    expect(kept.answers).to.deep.equal(IDS)
  })

  it('are kept nowhere once the card has expired: the text is a request of its own', async () => {
    const kept = await keptAt(AFTER, 'the European one')
    expect(kept.openCardReply).to.equal(false)
    expect(kept.answers).to.equal(undefined)
    expect(kept.query).to.equal('the European one')
  })

  it('on the tapped reply still check after the card expired', async () => {
    const kept = await keptAt(AFTER, 'User selections:\n1. "Which region?" → Europe')
    expect(kept.answers).to.deep.equal(IDS)
  })
})
