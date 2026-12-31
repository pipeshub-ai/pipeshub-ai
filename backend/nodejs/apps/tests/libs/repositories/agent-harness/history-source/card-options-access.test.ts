import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import {
  historyCardAccess,
  historyForModel,
  newReadable,
} from '../../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { formatPreviousConversations, historyTurns } from '../../../../../src/modules/enterprise_search/utils/utils'
import { asHistory, historyLabel } from '../../../../../src/libs/repositories/agent-harness/history-source/mongo'
import {
  NO_RECORD_OPTIONS,
  checkedHistoryCardAnswers,
  recordOptionsReadableBy,
} from '../../../../../src/libs/utils/card-options-access'
import { AIServiceCommand } from '../../../../../src/libs/commands/ai_service/ai.service.command'

/**
 * A question card stamped on the answer that raised it, with an option that names a record (`recordId`) the reader
 * can no longer read. Every way a stored conversation becomes model history (the live routes, through
 * `historyForModel`, and the durable import, through `asHistory`) leaves that option out; a check that cannot answer
 * leaves out every option that names a record.
 */
const appConfig: any = { aiBackend: 'http://localhost:8000', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' }
const OWNER = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const ORG = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const LOST = 'rec-lost'
const LOST_TITLE = 'Withdrawn planning memo'
const KEPT_TITLE = 'Public plan'
const card = {
  name: 'ask_user_question',
  questions: [
    {
      uuid: 'q-1',
      question: 'Which copy?',
      options: [
        { id: 'o1', label: LOST_TITLE, recordId: LOST },
        { id: 'o2', label: KEPT_TITLE, recordId: 'rec-ok' },
      ],
    },
  ],
  expiresAt: '2099-01-01T00:00:00Z',
}
const onlyLost = {
  ...card,
  questions: [{ uuid: 'q-2', question: 'Which one?', options: [{ id: 'o1', label: LOST_TITLE, recordId: LOST }] }],
}
const modelCard = {
  questions: [{ uuid: 'q-3', question: 'Which region?', options: [{ id: 'm1', label: 'EMEA' }, { id: 'm2', label: 'APAC' }] }],
}
const askPart = (preview?: unknown) => ({
  type: 'tool_call',
  toolCallId: 'c1',
  toolName: 'internaltools__ask_user_question',
  status: 'completed',
  resultSummary: preview === undefined ? 'Completed successfully' : '',
  ...(preview !== undefined ? { resultPreview: typeof preview === 'string' ? preview : JSON.stringify(preview) } : {}),
})
const rows = (stamped: unknown = card, preview?: unknown): any[] => [
  { _id: 'm1', seq: 0, messageType: 'user_query', content: 'Find the plan' },
  {
    _id: 'm2',
    seq: 1,
    messageType: 'bot_response',
    content: '',
    ...(stamped !== null ? { tools: [{ toolName: 'ask_user_question', toolResult: stamped }] } : {}),
    parts: [askPart(preview)],
  },
]
const stubAccess = (readable: string[] | 'down') =>
  sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
    if (this.uri.endsWith('/chat/records/access')) {
      if (readable === 'down') return { statusCode: 503, data: {}, msg: '' } as any
      return { statusCode: 200, data: { accessible: readable, accessibleUrls: [] }, msg: '' } as any
    }
    return { statusCode: 200, data: {}, msg: '' } as any
  })
const kernelHistory = async (messages: any[]) => {
  const memo = newReadable()
  const kept = await historyForModel(appConfig, { userId: OWNER, orgId: ORG }, messages, memo, { agentKey: undefined, ownerId: OWNER })
  return formatPreviousConversations(kept as any, historyCardAccess(memo))
}
const durableHistory = (messages: any[]) => messages.map((m) => asHistory(m))

describe('card options of records the reader cannot read, in every model history', () => {
  afterEach(() => sinon.restore())

  it('live routes: the option of a lost record is left out, the readable one stays', async () => {
    stubAccess(['rec-ok'])
    const wire = JSON.stringify(await kernelHistory(rows()))
    expect(wire).to.not.contain(LOST_TITLE)
    expect(wire).to.not.contain(LOST)
    // The readable option stays, by its record id and number: a record's title is never sent from a stored card.
    expect(wire).to.contain('rec-ok')
    expect(wire).to.not.contain(KEPT_TITLE)
  })

  it('durable import: the option of a lost record is not imported', () => {
    const wire = JSON.stringify(durableHistory(rows()))
    expect(wire, 'the durable history carries a card option of a record the reader can no longer read').to.not.contain(
      LOST_TITLE,
    )
  })

  it('durable import: no reader check runs there, so no option that names a record is imported (fails closed)', () => {
    const wire = JSON.stringify(durableHistory(rows()))
    expect(wire).to.not.contain(LOST_TITLE)
    expect(wire).to.not.contain(KEPT_TITLE)
    expect(wire).to.not.contain('rec-ok')
    expect(wire).to.not.contain(LOST)
  })

  it('durable import: a card whose options name no record is imported exactly as stored', () => {
    const [, answer] = durableHistory(rows(modelCard))
    const results = (answer!.turns[0] as any).tool_results as Array<{ result: string }>
    expect(results).to.have.length(1)
    expect(results[0]!.result).to.equal(JSON.stringify(modelCard))
  })

  it('live routes: a card whose only option names a lost record leaves no copy, not even in the call part', async () => {
    stubAccess(['rec-ok'])
    const wire = JSON.stringify(await kernelHistory(rows(onlyLost, onlyLost)))
    expect(wire).to.not.contain(LOST_TITLE)
  })

  it('durable import: a card kept only in the call part goes through the same check', () => {
    const wire = JSON.stringify(durableHistory(rows(null, card)))
    expect(wire).to.not.contain(LOST_TITLE)
    expect(wire).to.not.contain(KEPT_TITLE)
  })

  it('a card cut short in the call part cannot be checked, so it is not sent', () => {
    const whole = JSON.stringify(card)
    // Cut just after the title, before the option names its record: nothing in the text says a record is named.
    const cut = whole.slice(0, whole.indexOf(LOST_TITLE) + LOST_TITLE.length + 2)
    expect(cut).to.contain(LOST_TITLE)
    expect(cut).to.not.contain('recordId')
    const kernel = formatPreviousConversations(rows(null, cut), recordOptionsReadableBy(() => true))
    expect(JSON.stringify(kernel)).to.not.contain(LOST_TITLE)
    expect(JSON.stringify(durableHistory(rows(null, cut)))).to.not.contain(LOST_TITLE)
  })

  it('live routes: when the access check cannot answer, every option that names a record is left out', async () => {
    stubAccess('down')
    const wire = JSON.stringify(await kernelHistory(rows()))
    expect(wire).to.not.contain(LOST_TITLE)
    expect(wire).to.not.contain(KEPT_TITLE)
    expect(wire).to.contain('Find the plan')
  })

  it('a predicate that throws counts as unreadable', () => {
    const access = recordOptionsReadableBy(() => {
      throw new Error('boom')
    })
    const wire = JSON.stringify(formatPreviousConversations(rows(), access))
    expect(wire).to.not.contain(LOST_TITLE)
    expect(wire).to.not.contain(KEPT_TITLE)
  })

  it('a steered durable answer: the card in a segment before the taken message is checked too', () => {
    const steered: any = {
      seq: 3,
      messageType: 'bot_response',
      content: 'done',
      parts: [askPart(card), { type: 'user_input', content: 'the second one', consumed: true }, { type: 'text', content: 'done', isFinal: true }],
    }
    const wire = JSON.stringify(historyTurns(steered, NO_RECORD_OPTIONS))
    expect(wire).to.not.contain(LOST_TITLE)
    expect(wire).to.contain('the second one')
  })

  it('a durable reply naming the option of a lost record does not check against the imported history', () => {
    const turns = durableHistory(rows()).flatMap((m) => m.turns)
    expect(checkedHistoryCardAnswers(turns, [{ questionUuid: 'q-1', optionIds: ['o1'] }])).to.equal(undefined)
  })

  it('the label of the imported history still counts the answer', () => {
    expect(() => historyLabel(rows() as any)).to.not.throw()
  })
})
