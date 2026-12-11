import { expect } from 'chai'
import {
  CHOICE_MADE,
  idsMayAnswerACard,
  NO_RECORD_OPTIONS,
  RECORD_CHOICE_QUESTION,
  STORED_CARD_OPTIONS,
  checkedHistoryCardAnswers,
  storedHistoryCardReply,
  type CardOptionAccess,
} from '../../../../../src/libs/utils/card-options-access'
import { asHistory } from '../../../../../src/libs/repositories/agent-harness/history-source/mongo'
import {
  runHistoryTurns,
  withCheckedCardAnswers,
} from '../../../../../src/libs/repositories/agent-harness/run-admission-store/history-turns'
import { historySender } from '../../../../../src/modules/agent-harness/domain/session-audience'

/**
 * A durable reply to a card of records: the run's history withholds every option that names a record, so admission
 * checks the reply's ids against the card as stored, in the turns the sender's own history holds.
 */

const OWNER = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const OTHER = 'cccccccccccccccccccccccc'
const CARD = {
  name: 'ask_user_question',
  questions: [{
    uuid: 'q-version',
    question: RECORD_CHOICE_QUESTION,
    multiSelect: false,
    options: [
      { id: 'rec-2024', label: 'Option 1', recordId: 'rec-2024' },
      { id: 'rec-2025', label: 'Option 2', recordId: 'rec-2025' },
    ],
  }],
}
const REPLY = 'User selections:\n1. "Which leave policy?" → the 2025 leave policy'
const PICK = [{ questionUuid: 'q-version', optionIds: ['rec-2025'] }]

const conversation = (sender?: string): any[] => [
  { seq: 1, messageType: 'user_query', content: 'How much leave do I get?', ...(sender ? { senderId: sender } : {}) },
  {
    seq: 2,
    messageType: 'bot_response',
    content: RECORD_CHOICE_QUESTION,
    tools: [{ toolName: 'ask_user_question', toolResult: CARD }],
    ...(sender ? { senderId: sender } : {}),
  },
]
const read = (messages: any[], access: CardOptionAccess) => ({
  messages: messages.map((m) => asHistory(m, access)),
  lastSeq: messages.length,
  ledger: null,
})

describe('a durable reply to a card of records', () => {
  it('the run reads no option of a record: its history names none', () => {
    const turns = runHistoryTurns(read(conversation(), NO_RECORD_OPTIONS), null, false)
    expect(JSON.stringify(turns)).to.not.include('rec-2025')
    expect(checkedHistoryCardAnswers(turns, PICK)).to.equal(undefined)
  })

  it('a pick on the stored card is kept and stored as its number, never the words the client sent', () => {
    const turns = runHistoryTurns(read(conversation(), STORED_CARD_OPTIONS), null, false)
    const kept = checkedHistoryCardAnswers(turns, PICK)
    expect(kept).to.deep.equal(PICK)
    expect(storedHistoryCardReply(turns, REPLY, PICK, kept)).to.equal(
      `User selections:\n1. "${RECORD_CHOICE_QUESTION}" → Option 2`,
    )
  })

  it('an id the stored card did not offer is kept nowhere, and the reply says only that a choice was made', () => {
    const turns = runHistoryTurns(read(conversation(), STORED_CARD_OPTIONS), null, false)
    const forged = [{ questionUuid: 'q-version', optionIds: ['rec-secret'] }]
    const kept = checkedHistoryCardAnswers(turns, forged)
    expect(kept).to.equal(undefined)
    expect(storedHistoryCardReply(turns, REPLY, forged, kept)).to.equal(
      `User selections:\n1. "${RECORD_CHOICE_QUESTION}" → ${CHOICE_MADE}`,
    )
  })

  it("a card another person's turn showed is not one this person can answer", () => {
    const audience = { senderRef: historySender(OWNER), ownerRef: historySender(OWNER) }
    const theirs = runHistoryTurns(read(conversation(OTHER), STORED_CARD_OPTIONS), audience, false)
    expect(checkedHistoryCardAnswers(theirs, PICK)).to.equal(undefined)
    const own = runHistoryTurns(read(conversation(OWNER), STORED_CARD_OPTIONS), audience, false)
    expect(checkedHistoryCardAnswers(own, PICK)).to.deep.equal(PICK)
  })

  it('in a chat others read, the card the person answered still checks', () => {
    const turns = runHistoryTurns(read(conversation(), STORED_CARD_OPTIONS), null, true)
    expect(checkedHistoryCardAnswers(turns, PICK)).to.deep.equal(PICK)
  })
})

describe('a card reply admitted: the ids the run and the saved turn keep', () => {
  const turn = (answers?: typeof PICK) => ({
    query: REPLY,
    chatMode: 'quick',
    attachments: [],
    ...(answers !== undefined ? { answers } : {}),
  })
  const stored = () => runHistoryTurns(read(conversation(), STORED_CARD_OPTIONS), null, false)

  it('ids that check reach both the run and the saved turn', () => {
    const out = withCheckedCardAnswers({ query: REPLY, cardAnswers: PICK }, turn(), stored(), true)
    expect(out.input.cardAnswers).to.deep.equal(PICK)
    expect(out.turn.answers).to.deep.equal(PICK)
  })

  it('a regenerate whose stored ids no longer check keeps them on neither the run nor the regenerated turn', () => {
    // A regenerate restores the stored turn, ids and all, before they are checked against the cards as stored now.
    const restored = [{ questionUuid: 'q-version', optionIds: ['rec-gone'] }]
    const out = withCheckedCardAnswers({ query: REPLY, cardAnswers: restored }, turn(restored), stored(), true)
    expect(out.input).to.not.have.property('cardAnswers')
    expect(out.turn).to.not.have.property('answers')
  })

  it('ids beside a request of its own are kept on neither the run nor the turn, though they check', () => {
    const typed = 'the 2025 one'
    const out = withCheckedCardAnswers({ query: typed, cardAnswers: PICK }, turn(PICK), stored(), false)
    expect(out.input).to.not.have.property('cardAnswers')
    expect(out.turn).to.not.have.property('answers')
  })

  it('a reply with no ids leaves the turn as it is', () => {
    const reply: { query: string; cardAnswers?: undefined } = { query: REPLY }
    const out = withCheckedCardAnswers(reply, turn(), stored(), true)
    expect(out.input).to.deep.equal({ query: REPLY })
    expect(out.turn).to.deep.equal(turn())
  })
})

describe('whether ids sent with a message may answer a card', () => {
  it('the tapped reply may, whether or not the card is open', () => {
    for (const open of [true, false, undefined]) expect(idsMayAnswerACard(REPLY, open), String(open)).to.equal(true)
    expect(idsMayAnswerACard(`\x1c ${REPLY}`, undefined)).to.equal(true)
  })

  it('typed text may only while the card it follows is open', () => {
    expect(idsMayAnswerACard('the 2025 one', true)).to.equal(true)
    // Expired: a request of its own.
    expect(idsMayAnswerACard('the 2025 one', false)).to.equal(false)
    // After a turn that showed no card, or an approval's answer.
    expect(idsMayAnswerACard('the 2025 one', undefined)).to.equal(false)
    expect(idsMayAnswerACard('Tool approval: approve', undefined)).to.equal(false)
  })
})
