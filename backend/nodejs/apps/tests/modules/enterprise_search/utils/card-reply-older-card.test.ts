import { expect } from 'chai'
import {
  RECORD_CHOICE_QUESTION,
  checkedCardAnswers,
  readableCardReply,
  storedCardReply,
  storedHistoryCardReply,
} from '../../../../src/libs/utils/card-options-access'

/**
 * A reply may answer a card from an earlier turn, not only the turn it follows. Its text is rebuilt from the ids
 * against the question it names, wherever that card was saved: the title the client showed is never kept, and a
 * reader replays it from the ids.
 */
const TITLE = 'the Withdrawn planning memo'
const result = {
  questions: [
    {
      uuid: 'q-rec',
      question: 'Which report?',
      options: [
        { id: 'o1', label: 'Q3 report', recordId: 'rec-1' },
        { id: 'o2', label: 'Q4 report', recordId: 'rec-2' },
      ],
    },
  ],
}
const saved = [
  { messageType: 'user_query', content: 'find the report' },
  { messageType: 'tool_call', content: '', tools: [{ toolName: 'ask_user_question', toolResult: result }] },
  { messageType: 'bot_response', content: 'Which one?' },
  { messageType: 'user_query', content: 'what time is it?' },
  { messageType: 'bot_response', content: 'Noon.' },
]
const sent = `User selections:\n1. "Which report?" → ${TITLE}`
const answers = [{ questionUuid: 'q-rec', optionIds: ['o1'] }]
const rebuilt = `User selections:\n1. "${RECORD_CHOICE_QUESTION}" → Option 1`

describe('a reply to a card of records from an earlier turn', () => {
  it('checks its ids against that card', () => {
    expect(checkedCardAnswers(saved, answers)).to.deep.equal(answers)
  })

  it('is stored from its ids, without the title', () => {
    expect(storedCardReply(saved, sent, checkedCardAnswers(saved, answers))).to.equal(rebuilt)
  })

  it('is replayed from its ids for a reader', () => {
    const row = { messageType: 'user_query', content: sent, answers }
    expect(readableCardReply([...saved, row], saved.length, () => true)!.content).to.equal(rebuilt)
    expect(readableCardReply([...saved, row], saved.length, () => false)!.content).to.not.include(TITLE)
  })

  it('is stored from its ids after a history whose card is turns back', () => {
    const history = [
      { role: 'user_query', content: 'find the report' },
      { role: 'bot_response', content: 'Which one?', tool_results: [{ tool_name: 'ask_user_question', result }] },
      { role: 'user_query', content: 'what time is it?' },
      { role: 'bot_response', content: 'Noon.' },
    ]
    expect(storedHistoryCardReply(history, sent, answers, answers)).to.equal(rebuilt)
  })

  it('a plain reply after the later turn stays as typed', () => {
    expect(storedCardReply(saved, 'and tomorrow?', undefined)).to.equal('and tomorrow?')
  })
})

describe('reading every reply of a long chat', () => {
  it('reads each saved message a bounded number of times, not once per later reply', () => {
    const ROWS = 4_000
    let reads = 0
    const counted = (row: Record<string, unknown>) =>
      Object.defineProperty({ ...row }, 'tools', {
        get: () => {
          reads += 1
          return row.tools
        },
      })
    const chat = Array.from({ length: ROWS }, (_, i) =>
      counted(i % 2 === 0 ? { messageType: 'user_query', content: `question ${i}` } : { messageType: 'bot_response', content: 'answer' }),
    )
    // A card reply late in the chat still reads the whole chat once for the card it names.
    chat.push(counted({ messageType: 'user_query', content: sent, answers }))
    for (let i = 0; i < chat.length; i += 1) readableCardReply(chat, i, () => true)
    expect(reads).to.be.below(10 * chat.length)
  })
})
