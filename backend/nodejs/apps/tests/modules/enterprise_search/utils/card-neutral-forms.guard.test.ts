import 'reflect-metadata'
import { expect } from 'chai'
import fs from 'node:fs'
import path from 'node:path'
import {
  CHOICE_MADE,
  RECORD_CHOICE_QUESTION,
  readableHistoryToolResults,
  recordOptionsReadableBy,
  storedCardForm,
  storedCardReply,
  storedHistoryCardReply,
  withReadableCardOptions,
} from '../../../../src/libs/utils/card-options-access'
import {
  attachAskUserQuestionToMessage,
  formatPreviousConversations,
} from '../../../../src/modules/enterprise_search/utils/utils'
import { resolveCardReply } from '../../../../src/integrations/slack-bot/src/utils/ask-user-reply'

/**
 * No text taken from a record is ever stored in a card or a reply, or rendered from a stored copy: a card whose
 * options name records is kept as the template question, "Option N" labels and ids, whatever the card it came from
 * held. Every field of every form below is checked against the list of the fields a neutral card has, so a field
 * added to a card (or a reply) fails here until it is listed with what it may hold.
 */
const TITLE = 'Withdrawn planning memo'

/** A card of records with a title in every text it can carry, and fields no card is known to have, at every level. */
const plantedCard = () => ({
  name: 'ask_user_question',
  userIntent: `Find ${TITLE}`,
  expiresAt: '2099-01-01T00:00:00Z',
  summary: TITLE,
  questions: [
    {
      uuid: 'q-1',
      question: `Which copy of ${TITLE}?`,
      header: TITLE,
      description: TITLE,
      multiSelect: false,
      extra: { title: TITLE },
      options: [
        { id: 'rec-a', label: TITLE, recordId: 'rec-a', description: TITLE, kind: 'record', isUserInput: false, title: TITLE },
        { id: 'rec-b', label: `${TITLE} (v2)`, recordId: 'rec-b', kind: 'record', meta: { name: TITLE } },
      ],
    },
  ],
})

const ID = /^(q-1|rec-a|rec-b)$/
/** Each field a neutral card form has, by its path ([] for an array item), with what it may hold. */
const NEUTRAL_CARD_FIELDS: Record<string, (v: unknown) => boolean> = {
  name: (v) => v === 'ask_user_question',
  expiresAt: (v) => typeof v === 'string' && !Number.isNaN(Date.parse(v)) && /^[\d\-T:.Z+]+$/.test(v),
  'questions[].uuid': (v) => typeof v === 'string' && ID.test(v),
  'questions[].question': (v) => v === RECORD_CHOICE_QUESTION,
  'questions[].multiSelect': (v) => typeof v === 'boolean',
  'questions[].options[].id': (v) => typeof v === 'string' && ID.test(v),
  'questions[].options[].recordId': (v) => typeof v === 'string' && ID.test(v),
  'questions[].options[].label': (v) => typeof v === 'string' && /^Option \d+$/.test(v),
  'questions[].options[].isUserInput': (v) => v === false,
  'questions[].options[].kind': (v) => typeof v === 'string' && /^[a-z][a-z0-9_]{0,31}$/.test(v),
}

const leaves = (value: unknown, at = ''): Array<[string, unknown]> => {
  if (Array.isArray(value)) return value.flatMap((item) => leaves(item, `${at}[]`))
  if (typeof value === 'object' && value !== null)
    return Object.entries(value).flatMap(([key, item]) => leaves(item, at === '' ? key : `${at}.${key}`))
  return [[at, value]]
}

const expectNeutralCard = (form: unknown, where: string): void => {
  const card = typeof form === 'string' ? JSON.parse(form) : form
  expect(card, `${where}: no card`).to.be.an('object')
  for (const [field, value] of leaves(card)) {
    const allowed = NEUTRAL_CARD_FIELDS[field]
    expect(allowed, `${where}: field ${field} is not a neutral card field`).to.be.a('function')
    expect(allowed!(value), `${where}: ${field} holds ${JSON.stringify(value)}`).to.equal(true)
  }
  expect(JSON.stringify(card)).to.not.contain(TITLE)
}

const NEUTRAL_REPLY = new RegExp(
  `^User selections:(\\n\\d+\\. "${RECORD_CHOICE_QUESTION.replace(/[.?]/g, '\\$&')}" → ((Option \\d+|${CHOICE_MADE}|\\[No preference\\])(, )?)+)+$`,
)

const cardRow = (card: unknown) => [
  { _id: 'm1', messageType: 'user_query', content: 'Find it' },
  { _id: 'm2', messageType: 'bot_response', content: RECORD_CHOICE_QUESTION, tools: [{ toolName: 'ask_user_question', toolResult: card }] },
]

describe('stored and rendered card forms hold no record text', () => {
  it('the card as stored', () => {
    expectNeutralCard(storedCardForm(plantedCard()), 'object')
    expectNeutralCard(storedCardForm(JSON.stringify(plantedCard())), 'JSON text')
  })

  it('the card in model history, every option readable', () => {
    const turns = formatPreviousConversations(cardRow(plantedCard()) as any, recordOptionsReadableBy(() => true))
    const rows = turns.flatMap((t: any) => t.tool_results ?? [])
    expect(rows).to.have.length(1)
    for (const [field, value] of leaves(rows[0])) {
      if (field === 'result') continue
      expect(['tool_id', 'tool_name', 'status'], `history row field ${field}`).to.include(field)
      expect(String(value)).to.not.contain(TITLE)
    }
    expectNeutralCard(rows[0].result, 'history row')
  })

  it('a history row\'s summary and arguments, every option readable', () => {
    const [row] = readableHistoryToolResults(
      [{ tool_name: 'internaltools__ask_user_question', result: JSON.stringify(plantedCard()), result_summary: TITLE, args: plantedCard() }],
      recordOptionsReadableBy(() => true),
    )
    expect(Object.keys(row!).sort()).to.deep.equal(['result', 'tool_name'])
    expectNeutralCard(row!.result, 'history row')
  })

  it('the card in the reader view, in its tool rows and in a question-call part', () => {
    const view = withReadableCardOptions(
      {
        messageType: 'bot_response',
        tools: [{ toolName: 'ask_user_question', toolResult: plantedCard() }],
        parts: [{ type: 'tool_call', toolName: 'internaltools__ask_user_question', toolCallId: 'c1', status: 'completed', resultPreview: JSON.stringify(plantedCard()), resultSummary: TITLE, args: JSON.stringify(plantedCard()) }],
      },
      () => true,
    )
    expectNeutralCard((view.tools![0] as any).toolResult, 'view tool row')
    const part = view.parts![0] as Record<string, unknown>
    expect(Object.keys(part).sort()).to.deep.equal(['resultPreview', 'status', 'toolCallId', 'toolName', 'type'])
    expectNeutralCard(part.resultPreview, 'view part')
  })

  it('the reply as stored, whatever the client sent', () => {
    const saved = cardRow(plantedCard())
    const sent = `User selections:\n1. "Which copy of ${TITLE}?" → ${TITLE}`
    for (const [answers, kept] of [
      [[{ questionUuid: 'q-1', optionIds: ['rec-a', 'rec-b'] }], [{ questionUuid: 'q-1', optionIds: ['rec-a', 'rec-b'] }]],
      [[{ questionUuid: 'q-1', optionIds: ['rec-a'], text: 'and' }], [{ questionUuid: 'q-1', optionIds: ['rec-a'] }]],
      [[{ questionUuid: 'q-1', optionIds: ['__no_preference__'] }], [{ questionUuid: 'q-1', optionIds: ['__no_preference__'] }]],
      [[{ questionUuid: 'q-x', optionIds: ['forged'] }], undefined],
      [undefined, undefined],
    ] as const) {
      const stored = storedCardReply(saved as any, sent, kept as any)
      expect(stored, JSON.stringify(answers)).to.match(NEUTRAL_REPLY)
    }
  })

  it('the card stamped on an answer', () => {
    const message = attachAskUserQuestionToMessage({ messageType: 'bot_response', content: '' } as any, plantedCard())
    expectNeutralCard((message.tools as any[])[0].toolResult, 'stamped card')
  })

  it('the reply as a run stores it, after the history it reads', () => {
    const turns = [
      { role: 'user_query', content: 'Find it' },
      { role: 'bot_response', content: '', tool_results: [{ tool_name: 'internaltools__ask_user_question', result: JSON.stringify(plantedCard()), status: 'success' }] },
    ]
    const sent = `User selections:\n1. "Which copy of ${TITLE}?" → ${TITLE}`
    const answers = [{ questionUuid: 'q-1', optionIds: ['rec-b'] }]
    expect(storedHistoryCardReply(turns, sent, answers, answers)).to.match(NEUTRAL_REPLY)
    // The run's history holds no record option (the durable import keeps none), so the ids did not check.
    expect(storedHistoryCardReply(turns.slice(0, 1), sent, answers, undefined)).to.match(NEUTRAL_REPLY)
  })

  it('every place that keeps a reply\'s ids stores its text through the neutral form', () => {
    const SRC = path.resolve(__dirname, '../../../../src')
    const files = (dir: string): string[] =>
      fs.readdirSync(dir, { withFileTypes: true }).flatMap((e) =>
        e.isDirectory() ? files(path.join(dir, e.name)) : e.name.endsWith('.ts') ? [path.join(dir, e.name)] : [],
      )
    // The two helpers that keep ids are checked through their callers.
    const helpers = ['card-options-access.ts', path.join('run-admission-store', 'history-turns.ts')]
    const keepers = files(SRC).filter((f) => !helpers.some((h) => f.endsWith(h))).flatMap((f) => {
      const text = fs.readFileSync(f, 'utf8')
      return /\b(checkedCardAnswers|checkedHistoryCardAnswers|withCheckedCardAnswers|keptCardReply)\(/.test(text)
        ? [[path.relative(SRC, f), text] as const]
        : []
    })
    expect(keepers.map(([f]) => f).sort()).to.deep.equal([
      'libs/repositories/agent-harness/run-admission-store/mongo.ts',
      'libs/repositories/agent-harness/run-admission-store/pg.ts',
      'modules/enterprise_search/utils/follow-up-turn.ts',
      'modules/enterprise_search/utils/utils.ts',
    ])
    for (const [file, text] of keepers)
      expect(text, `${file} keeps a reply's ids without storing its neutral text`).to.match(
        /\b(storedCardReply|storedHistoryCardReply|keptCardReply)\(/,
      )
  })

  it('the Slack reply to a card of records', () => {
    const stored = storedCardForm(plantedCard()) as any
    for (const [card, reply] of [[plantedCard(), '1'], [plantedCard(), '2'], [stored, '1'], [stored, 'Option 2']] as const) {
      const resolved = resolveCardReply(card as any, reply)
      expect(resolved, reply).to.not.equal(null)
      expect(resolved!.text, reply).to.match(NEUTRAL_REPLY)
      for (const [field, value] of leaves(resolved!.answers)) {
        expect(['[].questionUuid', '[].optionIds[]'], field).to.include(field)
        expect(String(value)).to.match(ID)
      }
    }
  })
})
