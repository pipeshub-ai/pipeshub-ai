import { expect } from 'chai'
import {
  CHOICE_MADE,
  RECORD_CHOICE_QUESTION,
  checkedCardAnswers,
  checkedHistoryCardAnswers,
  readableCardReply,
  storedCardReply,
} from '../../../../src/libs/utils/card-options-access'

/**
 * A reply to a question whose options name records never stores or replays words the client typed: they can name a
 * record (or anything else) the reader may not see. "Something else" with typed words, or typed words with no option,
 * read as `CHOICE_MADE` there, in the stored text, in the stored ids and in what a later reader is shown. A question
 * of plain options keeps the words the person typed.
 */

const TYPED = 'the Withdrawn planning memo'
const recordCard = {
  messageType: 'tool_call',
  content: '',
  tools: [
    {
      toolName: 'ask_user_question',
      toolResult: {
        questions: [
          {
            uuid: 'q-rec',
            question: 'Which report?',
            options: [
              { id: 'o1', label: 'Q3 report', recordId: 'rec-1' },
              { id: '__something_else__', label: 'Something else', isUserInput: true },
              { id: 'o-type', label: 'Type a title', isUserInput: true },
            ],
          },
          { uuid: 'q-plain', question: 'Format?', options: [{ id: 'pdf', label: 'PDF' }] },
        ],
      },
    },
  ],
}
const saved = [recordCard]
const chose = `"${RECORD_CHOICE_QUESTION}" → ${CHOICE_MADE}`

describe('a reply to a question of records keeps no typed words', () => {
  for (const [name, optionIds] of [
    ['"something else" with typed words', ['__something_else__']],
    ['typed words with no option picked', []],
    ['typed words in an option that takes them', ['o-type']],
  ] as const) {
    describe(name, () => {
      const answers = [{ questionUuid: 'q-rec', optionIds: [...optionIds], text: TYPED }]

      it('stores the reply text as a choice made, not the words', () => {
        const kept = checkedCardAnswers(saved, answers)
        const stored = storedCardReply(saved, `User selections:\n1. "Which report?" → ${TYPED}`, kept)
        expect(stored).to.not.include(TYPED)
        expect(stored).to.equal(`User selections:\n1. ${optionIds[0] === 'o-type' ? `"${RECORD_CHOICE_QUESTION}" → Option 3` : chose}`)
      })

      it('keeps the ids but not the words, for storage and for the run', () => {
        expect(checkedCardAnswers(saved, answers)).to.deep.equal([{ questionUuid: 'q-rec', optionIds: [...optionIds] }])
        const history = [{ role: 'bot_response', content: '', tool_results: [{ tool_name: 'ask_user_question', result: recordCard.tools[0]!.toolResult }] }]
        expect(JSON.stringify(checkedHistoryCardAnswers(history, answers))).to.not.include(TYPED)
      })

      it('replays a row stored with the words as a choice made', () => {
        const row = { messageType: 'user_query', content: `User selections:\n1. "Which report?" → ${TYPED}`, answers }
        const read = readableCardReply([...saved, row], 1, () => true)
        expect(read!.content).to.not.include(TYPED)
      })
    })
  }

  it('keeps the words typed for a question of plain options', () => {
    const answers = [{ questionUuid: 'q-plain', optionIds: [] as string[], text: 'Markdown please' }]
    expect(checkedCardAnswers(saved, answers)).to.deep.equal(answers)
  })

  it('keeps them in the reply rebuilt beside a question of records, stored and read', () => {
    const answers = [
      { questionUuid: 'q-rec', optionIds: ['o1'] },
      { questionUuid: 'q-plain', optionIds: [] as string[], text: 'Markdown please' },
    ]
    const kept = checkedCardAnswers(saved, answers)
    const sent = 'User selections:\n1. "Which report?" → Q3 report\n2. "Format?" → Markdown please'
    const stored = `User selections:\n1. "${RECORD_CHOICE_QUESTION}" → Option 1\n2. "Format?" → Markdown please`
    expect(storedCardReply(saved, sent, kept)).to.equal(stored)
    const row = { messageType: 'user_query', content: stored, answers: kept }
    expect(readableCardReply([...saved, row], 1, () => true)!.content).to.equal(stored)
  })
})
