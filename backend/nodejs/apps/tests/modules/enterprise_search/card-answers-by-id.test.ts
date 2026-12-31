import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import fs from 'node:fs'
import path from 'node:path'
import {
  addMessageStreamParamsSchema,
  agentAddMessageParamsSchema,
  enterpriseSearchStreamCreateSchema,
} from '../../../src/modules/enterprise_search/validators/es_validators'
import { buildAiChatRequest } from '../../../src/modules/enterprise_search/utils/ai-chat-payload'
import { buildUserQueryMessage, formatPreviousConversations, historyTurns } from '../../../src/modules/enterprise_search/utils/utils'
import { chatTurnFieldRole, chatTurnInput } from '../../../src/modules/agent-harness/transport/chat-turn-route'
import {
  cardOptionRecordIds,
  checkedCardAnswers,
  hiddenCardReply,
  checkedHistoryCardAnswers,
  isCardReply,
  NO_RECORD_OPTIONS,
  rowsBefore,
  RECORD_CHOICE_QUESTION,
  withReadableCardOptions,
} from '../../../src/libs/utils/card-options-access'
import { redactMessagesFor } from '../../../src/modules/enterprise_search/utils/viewer-redaction'
import { AIServiceCommand } from '../../../src/libs/commands/ai_service/ai.service.command'
import { shapeHarnessFields } from '../../../src/libs/repositories/conversation/pg-schema'

/**
 * A reply to a question card carries the options it picked by id (`answers`) beside its `User selections:` text,
 * from the request through storage and history to the AI service, and each reader sees only what is theirs.
 */

const CONVERSATION = '507f1f77bcf86cd799439011'
const TEXT = 'User selections:\n1. "Which report?" → Q3 report'
const ANSWERS = [{ questionUuid: 'q-1', optionIds: ['rec-b'] }]

const addBody = (extra: Record<string, unknown> = {}) => ({
  params: { conversationId: CONVERSATION },
  body: { query: TEXT, chatMode: 'internal_search', ...extra },
})

describe('card replies carry option ids', () => {
  afterEach(() => sinon.restore())

  describe('the add-message request', () => {
    it('takes answers beside the reply text', () => {
      const parsed = addMessageStreamParamsSchema.safeParse(addBody({ answers: ANSWERS }))
      expect(parsed.success).to.equal(true)
      expect(parsed.success && parsed.data.body.answers).to.deep.equal(ANSWERS)
      expect(parsed.success && parsed.data.body.query).to.equal(TEXT)
    })

    it('takes them on an agent follow-up too', () => {
      const parsed = agentAddMessageParamsSchema.safeParse({
        params: { agentKey: 'a1', conversationId: CONVERSATION },
        body: { query: TEXT, chatMode: 'quick', answers: [{ questionUuid: 'q-1', optionIds: [], text: 'my own words' }] },
      })
      expect(parsed.success).to.equal(true)
    })

    for (const [name, answers] of [
      ['an empty list', []],
      ['a question without its uuid', [{ optionIds: ['a'] }]],
      ['an empty option id', [{ questionUuid: 'q', optionIds: [''] }]],
      ['too many options', [{ questionUuid: 'q', optionIds: Array.from({ length: 9 }, (_, i) => `o${i}`) }]],
      ['too many answers', Array.from({ length: 13 }, (_, i) => ({ questionUuid: `q${i}`, optionIds: [] }))],
      ['a uuid over 64 characters', [{ questionUuid: 'q'.repeat(65), optionIds: [] }]],
      ['a text instead of a list', 'User selections: 1'],
    ] as const) {
      it(`refuses ${name}`, () => {
        expect(addMessageStreamParamsSchema.safeParse(addBody({ answers })).success).to.equal(false)
      })
    }

    it('still drops a top-level field it does not know, so an older server ignores answers', () => {
      const parsed = enterpriseSearchStreamCreateSchema.safeParse({
        body: { query: 'q', chatMode: 'internal_search', answers: ANSWERS, someFutureField: 1 },
      })
      expect(parsed.success).to.equal(true)
      expect(parsed.success && 'answers' in parsed.data.body).to.equal(false)
      expect(parsed.success && 'someFutureField' in parsed.data.body).to.equal(false)
    })

    it('still refuses an unknown key inside filters', () => {
      expect(addMessageStreamParamsSchema.safeParse(addBody({ answers: ANSWERS, filters: { notAFilter: ['x'] } })).success).to.equal(false)
    })
  })

  describe('the AI-service request', () => {
    const context = { conversationId: 'c1', previousConversations: [], isNewConversation: false, inProject: false, measurementFrames: false }

    for (const [name, target, body] of [
      ['a search chat', { kind: 'assistant' }, { chatMode: 'internal_search' }],
      ["the assistant's agent mode", { kind: 'assistant' }, { chatMode: 'agent:quick' }],
      ['a saved agent', { kind: 'agent', agentKey: 'a1' }, { chatMode: 'quick' }],
    ] as const) {
      it(`forwards answers for ${name}`, () => {
        const { payload } = buildAiChatRequest(target, { query: TEXT, answers: ANSWERS, ...body }, context)
        expect(payload.answers).to.deep.equal(ANSWERS)
        expect(payload.query).to.equal(TEXT)
      })
    }

    it('sends no answers key when the reply has none', () => {
      const { payload } = buildAiChatRequest({ kind: 'assistant' }, { query: TEXT, chatMode: 'internal_search' }, context)
      expect('answers' in payload).to.equal(false)
    })
  })

  describe('storage and history', () => {
    it('stores the ids with the reply, and nothing when there are none', () => {
      expect(buildUserQueryMessage(TEXT, undefined, 'quick', undefined, undefined, undefined, undefined, ANSWERS).answers).to.deep.equal(ANSWERS)
      expect('answers' in buildUserQueryMessage(TEXT, undefined, 'quick', undefined, undefined, undefined, undefined, [])).to.equal(false)
      expect('answers' in buildUserQueryMessage('hello')).to.equal(false)
    })

    it('keeps the ids in the PostgreSQL row, and only their own fields', () => {
      const shaped = shapeHarnessFields({ answers: [{ questionUuid: 'q-1', optionIds: ['rec-b'], text: 'x', extra: 1 }] })
      expect(shaped).to.deep.equal({ answers: [{ questionUuid: 'q-1', optionIds: ['rec-b'], text: 'x' }] })
      expect(shapeHarnessFields({ answers: [] })).to.equal(null)
    })

    it("gives the AI service the owner's reply with its ids", () => {
      const turns = formatPreviousConversations([
        { messageType: 'user_query', content: 'Find the report' },
        { messageType: 'bot_response', content: '' },
        { messageType: 'user_query', content: TEXT, answers: ANSWERS },
      ] as any)
      expect(turns[2]).to.deep.include({ role: 'user_query', content: TEXT, answers: ANSWERS })
      expect('answers' in turns[0]!).to.equal(false)
    })

    it("never passes on another person's reply or its ids", () => {
      const turns = formatPreviousConversations([
        { messageType: 'user_query', content: 'Find the report' },
        { messageType: 'bot_response', content: '' },
        { messageType: 'user_query', content: TEXT, answers: ANSWERS, senderId: 'cccccccccccccccccccccccc' },
        { messageType: 'bot_response', content: 'done', senderId: 'cccccccccccccccccccccccc' },
      ] as any)
      expect(JSON.stringify(turns)).to.not.contain('rec-b')
      expect(JSON.stringify(turns)).to.not.contain('Q3 report')
    })
  })

  describe('the durable route', () => {
    it('serves a reply that carries ids where it serves the same reply without them', () => {
      expect(chatTurnFieldRole('answers')).to.equal('served')
      const without = chatTurnInput({ query: TEXT, chatMode: 'auto' }, 'agent')
      const withIds = chatTurnInput({ query: TEXT, chatMode: 'auto', answers: ANSWERS }, 'agent')
      expect(without).to.not.equal(null)
      // The ids ride in the run's input as `cardAnswers`, beside the same text (the run reads them once they check
      // against the saved card); nothing else of the input changes.
      const { cardAnswers, ...rest } = withIds as NonNullable<typeof withIds>
      expect(rest).to.deep.equal(without)
      expect(cardAnswers).to.deep.equal(ANSWERS)
    })
  })

  describe('the ids a reply may keep', () => {
    const saved = [
      { messageType: 'tool_call', tools: [{ toolName: 'ask_user_question', toolResult: JSON.stringify({ questions: [{ uuid: 'q-1', options: [{ id: 'a' }, { id: 'b' }] }, { uuid: 'q-2', options: [{ id: 'x' }] }] }) }] },
      { messageType: 'bot_response', content: 'Done.', answerChoices: { id: 'blk-1', label: 'More', options: [{ id: 'o1' }, { id: 'o2' }] } },
    ]
    const keep = (answers: unknown) => checkedCardAnswers(saved, answers as never)

    it('keeps ids that are options of a saved card, of a saved block, or the card\'s own choices', () => {
      const answers = [{ questionUuid: 'q-1', optionIds: ['a', 'b'] }, { questionUuid: 'q-2', optionIds: ['__no_preference__'] }, { questionUuid: 'blk-1', optionIds: ['o2'] }]
      expect(keep(answers)).to.deep.equal(answers)
    })

    it('keeps none when any id is not on its question, or the question was never saved', () => {
      for (const bad of [
        [{ questionUuid: 'q-1', optionIds: ['x'] }],
        [{ questionUuid: 'q-1', optionIds: ['a', 'nope'] }],
        [{ questionUuid: 'q-3', optionIds: ['a'] }],
        [{ questionUuid: 'blk-1', optionIds: ['__something_else__'] }],
        [{ questionUuid: 'q-1', optionIds: ['a'] }, { questionUuid: 'q-2', optionIds: ['a'] }],
        // One question answered twice: Python refuses the whole set, so Node keeps none of it either.
        [{ questionUuid: 'q-1', optionIds: ['a'] }, { questionUuid: 'q-1', optionIds: ['b'] }],
      ]) {
        expect(keep(bad), JSON.stringify(bad)).to.equal(undefined)
      }
      expect(keep(undefined)).to.equal(undefined)
      expect(keep([])).to.equal(undefined)
      expect(checkedCardAnswers([], [{ questionUuid: 'q-1', optionIds: [] }])).to.equal(undefined)
    })
  })

  describe('what a reader sees', () => {
    const card = (options: unknown[], asText = false) => {
      const payload = {
        name: 'ask_user_question',
        questions: [
          { uuid: 'q-1', question: 'Which report?', options },
          { uuid: 'q-2', question: 'Format?', options: [{ id: 'pdf', label: 'PDF' }] },
        ],
      }
      return {
        messageType: 'tool_call',
        content: '',
        tools: [{ toolName: 'ask_user_question', toolResult: asText ? JSON.stringify(payload) : payload }],
      }
    }
    const opts = [
      { id: 'rec-a', label: 'Q3 report', recordId: 'rec-a' },
      { id: 'rec-b', label: 'Q3 report', recordId: 'rec-b' },
    ]

    it('lists the records the options name', () => {
      expect(cardOptionRecordIds(card(opts))).to.deep.equal(['rec-a', 'rec-b'])
      expect(cardOptionRecordIds(card(opts, true))).to.deep.equal(['rec-a', 'rec-b'])
      expect(cardOptionRecordIds({ messageType: 'bot_response', tools: [{ toolName: 'search', toolResult: { questions: [{ options: opts }] } }] })).to.deep.equal([])
    })

    it('drops an option whose record the reader cannot read, as object or as JSON text', () => {
      for (const asText of [false, true]) {
        const view = withReadableCardOptions(card(opts, asText), (id) => id === 'rec-b')
        const result = (view.tools![0] as any).toolResult
        const payload = typeof result === 'string' ? JSON.parse(result) : result
        expect(payload.questions[0].options.map((o: any) => o.id)).to.deep.equal(['rec-b'])
        expect(payload.questions[1].options).to.have.length(1)
      }
    })

    it('drops a question left with no option, and a card left with no question', () => {
      const one = withReadableCardOptions(card(opts), () => false)
      expect((one.tools![0] as any).toolResult.questions.map((q: any) => q.uuid)).to.deep.equal(['q-2'])
      const only = { messageType: 'tool_call', tools: [{ toolName: 'internaltools__ask_user_question', toolResult: { questions: [{ uuid: 'q', options: opts }] } }] }
      expect(withReadableCardOptions(only, () => false).tools).to.deep.equal([])
    })

    it('leaves a card whose options name no record exactly as stored', () => {
      const plain = card([{ id: 'opt_yes', label: 'Yes' }])
      expect(withReadableCardOptions(plain, () => false)).to.equal(plain)
      expect(withReadableCardOptions(plain, () => false, undefined, () => true)).to.equal(plain)
    })

    it('drops an option whose record could not be checked, and keeps a card that check left empty', () => {
      const view = withReadableCardOptions(card(opts), (id) => id === 'rec-b', undefined, (id) => id === 'rec-a')
      expect((view.tools![0] as any).toolResult.questions[0].options.map((o: any) => o.id)).to.deep.equal(['rec-b'])
      const only = { messageType: 'tool_call', tools: [{ toolName: 'internaltools__ask_user_question', toolResult: { questions: [{ uuid: 'q', options: opts }] } }] }
      const kept = withReadableCardOptions(only, () => false, undefined, () => true)
      expect(kept.tools).to.have.length(1)
      expect(JSON.stringify(kept.tools)).to.not.contain('rec-a')
    })

    it('hides a card reply, text and ids, from a reader who does not own it', () => {
      const reply = { messageType: 'user_query', content: TEXT, answers: ANSWERS }
      expect(isCardReply(reply)).to.equal(true)
      expect(isCardReply({ messageType: 'user_query', content: 'hello' })).to.equal(false)
      const hidden = hiddenCardReply(reply)
      expect(hidden.content).to.equal('')
      expect('answers' in hidden).to.equal(false)
    })

    it('knows a card reply by its link to a card, whatever its text says', () => {
      // It names a card or a block by id.
      expect(isCardReply({ messageType: 'user_query', content: 'Use another copy: Q3 report', answers: ANSWERS })).to.equal(true)
      // It directly follows a row that holds a card.
      expect(isCardReply({ messageType: 'user_query', content: 'the second one' }, card(opts))).to.equal(true)
      // An ordinary question after an ordinary answer is not one, nor is a bot row.
      expect(isCardReply({ messageType: 'user_query', content: 'hello' }, { messageType: 'bot_response', content: 'Done.' })).to.equal(false)
      expect(isCardReply({ messageType: 'user_query', content: 'hello', answers: [] })).to.equal(false)
      expect(isCardReply({ messageType: 'bot_response', content: 'x', answers: ANSWERS }, card(opts))).to.equal(false)
    })

    const appConfig: any = { aiBackend: 'http://localhost:8000', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' }
    const OWNER = 'aaaaaaaaaaaaaaaaaaaaaaaa'
    const VIEWER = 'cccccccccccccccccccccccc'
    const ORG = 'bbbbbbbbbbbbbbbbbbbbbbbb'
    const stubAccess = (readable: string[] | null): string[][] => {
      const asked: string[][] = []
      sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
        if (this.uri.endsWith('/chat/records/access')) {
          asked.push(JSON.parse(this.body).recordIds ?? [])
          if (readable === null) throw new Error('access service down')
          return { statusCode: 200, data: { accessible: readable, accessibleUrls: [] }, msg: '' } as any
        }
        return { statusCode: 200, data: {}, msg: '' } as any
      })
      return asked
    }
    const conversation = () => [
      { messageType: 'user_query', content: 'Find the report' },
      card(opts),
      { messageType: 'user_query', content: TEXT, answers: ANSWERS },
      { messageType: 'bot_response', content: 'Here it is.' },
    ]
    const optionIdsOf = (messages: any[]) =>
      ((messages[1].tools ?? [])[0]?.toolResult?.questions?.[0]?.options ?? []).map((o: any) => o.id)

    it("the owner sees the options they can still read, checked in the message read's one access call", async () => {
      const asked = stubAccess(['rec-b'])
      const view = (await redactMessagesFor(appConfig, { userId: OWNER, orgId: ORG }, conversation() as any, () => OWNER)) as any[]
      expect(optionIdsOf(view)).to.deep.equal(['rec-b'])
      // The reply to a card of records reads as its ids say, never as the text sent: the option by its number.
      expect(view[2].content).to.equal('User selections:\n1. "Several documents match. Which one should I use?" → Option 2')
      expect(view[2].answers).to.deep.equal(ANSWERS)
      expect(asked).to.have.length(1)
      expect(asked[0]).to.include.members(['rec-a', 'rec-b'])
    })

    it('an access check that cannot answer shows no option that names a record', async () => {
      stubAccess(null)
      const view = (await redactMessagesFor(appConfig, { userId: OWNER, orgId: ORG }, conversation() as any, () => OWNER)) as any[]
      expect(JSON.stringify(view[1])).to.not.contain('rec-a')
      expect(JSON.stringify(view[1])).to.not.contain('rec-b')
    })

    it('a reader who does not own the conversation sees neither the card nor the reply', async () => {
      stubAccess(['rec-a', 'rec-b'])
      const view = (await redactMessagesFor(appConfig, { userId: VIEWER, orgId: ORG }, conversation() as any, () => OWNER)) as any[]
      const wire = JSON.stringify(view)
      for (const leaked of ['rec-a', 'rec-b', 'Q3 report', 'Which report?']) expect(wire).to.not.contain(leaked)
      expect(view[2].content).to.equal('')
      expect(view[0].content).to.equal('Find the report')
    })

    describe('a reply whose text does not start with the selections prefix', () => {
      const TITLE = 'Confidential merger memo'
      const block = { id: 'blk-1', label: 'Use another copy', options: [{ id: 'o1', recordId: 'rec-secret' }, { id: 'o2' }] }
      const pickConversation = () => [
        { messageType: 'user_query', content: 'Summarise the plan' },
        { messageType: 'bot_response', content: 'Plan summary.', citations: [], answerChoices: block },
        { messageType: 'user_query', content: `Use another copy: ${TITLE}`, answers: [{ questionUuid: 'blk-1', optionIds: ['o1'] }] },
        { messageType: 'bot_response', content: 'Re-answered.' },
        { messageType: 'user_query', content: 'And the budget?' },
      ]

      it('is hidden from a reader who does not own the conversation, text and ids', async () => {
        stubAccess([])
        const view = (await redactMessagesFor(appConfig, { userId: VIEWER, orgId: ORG }, pickConversation() as any, () => OWNER)) as any[]
        expect(view[2].content).to.equal('')
        expect(view[2]).to.not.have.property('answers')
        expect(JSON.stringify(view)).to.not.contain(TITLE)
        expect(JSON.stringify(view)).to.not.contain('rec-secret')
        // The questions around it are the viewer's to read.
        expect(view[0].content).to.equal('Summarise the plan')
        expect(view[4].content).to.equal('And the budget?')
      })

      it('is shown to the owner with its ids', async () => {
        stubAccess(['rec-secret'])
        const view = (await redactMessagesFor(appConfig, { userId: OWNER, orgId: ORG }, pickConversation() as any, () => OWNER)) as any[]
        // A pick from a block of records reads as its ids say, in the neutral form, as a reply to a card of records does.
        expect(view[2].content).to.equal(`User selections:\n1. "${RECORD_CHOICE_QUESTION}" → Option 1`)
        expect(view[2].answers).to.deep.equal([{ questionUuid: 'blk-1', optionIds: ['o1'] }])
      })

      it('is hidden when it carries no ids but directly follows a card', async () => {
        stubAccess(['rec-a', 'rec-b'])
        const messages = [
          { messageType: 'user_query', content: 'Find the report' },
          card(opts),
          { messageType: 'user_query', content: 'the one from March, please' },
          { messageType: 'bot_response', content: 'Here it is.' },
          { messageType: 'user_query', content: 'Thanks, and the budget?' },
        ]
        const view = (await redactMessagesFor(appConfig, { userId: VIEWER, orgId: ORG }, messages as any, () => OWNER)) as any[]
        expect(view[2].content).to.equal('')
        expect(view[4].content).to.equal('Thanks, and the budget?')
      })
    })
  })
})

/**
 * The rows a card turn really stores, from the golden transcript of an agent card turn: the question, the `tool_call`
 * row with the card, and the answer whose `parts` keep only the card call (its result is a summary). Then a reply.
 */
describe('a card turn as it is stored', () => {
  afterEach(() => sinon.restore())
  const golden = JSON.parse(
    fs.readFileSync(path.join(__dirname, '../../contracts/golden/agent_ask_user_question.transcript.json'), 'utf8'),
  )
  const rows = (): any[] => (Array.isArray(golden) ? golden : golden.messages).map((m: any) => JSON.parse(JSON.stringify(m)))
  // The same turn as an answer saved before cards were stamped on it: the card only on its own row.
  const unstampedRows = (): any[] => rows().map((m) => (m.messageType === 'bot_response' ? { ...m, tools: [] } : m))
  const OWNER = 'aaaaaaaaaaaaaaaaaaaaaaaa'
  const VIEWER = 'cccccccccccccccccccccccc'
  const ORG = 'bbbbbbbbbbbbbbbbbbbbbbbb'
  const appConfig: any = { aiBackend: 'http://localhost:8000', jwtSecret: 'x', scopedJwtSecret: 'y' }
  const savedCard = () => rows().find((m) => m.messageType === 'tool_call').tools[0].toolResult

  it('hides a typed reply to the card from a share viewer', async () => {
    sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: { accessible: [], accessibleUrls: [] }, msg: '' } as any)
    const typed = 'Europe please, the SECRET-REGION-memo'
    const v = (await redactMessagesFor(appConfig, { userId: VIEWER, orgId: ORG } as any,
      [...rows(), { messageType: 'user_query', content: typed }] as any, () => OWNER)) as any[]
    expect(JSON.stringify(v)).to.not.contain(typed)
  })

  it('sends the saved card, with its question uuid, option ids and expiry, as the card call\'s result', () => {
    const msgs = [...rows(), { messageType: 'user_query', content: 'User selections:\n1. "Which region should the report cover?" → Europe', answers: [{ questionUuid: 'uuid-4', optionIds: ['opt_europe'] }] }]
    const history = formatPreviousConversations(msgs as any) as any[]
    const bot = history.find((t) => t.role === 'bot_response')
    const results = (bot?.tool_results ?? []).filter((r: any) => String(r.tool_name).includes('ask_user_question'))
    expect(results, JSON.stringify(bot?.tool_results)).to.have.length(1)
    // The call keeps its own id and arguments; its result is the card the server saved.
    expect(results[0].tool_id).to.equal('call-ask')
    expect(results[0].args.questions[0].question).to.equal('Which region should the report cover?')
    expect(results[0].status).to.equal('success')
    expect(JSON.parse(results[0].result)).to.deep.equal(savedCard())
    expect(JSON.parse(results[0].result).expiresAt).to.be.a('string')
  })

  it('falls back to the call\'s own preview when no card row was saved', () => {
    const msgs = unstampedRows().filter((m) => m.messageType !== 'tool_call')
    const bot = (formatPreviousConversations(msgs as any) as any[]).find((t) => t.role === 'bot_response')
    const card = JSON.parse(bot.tool_results[0].result)
    expect(card.questions[0].uuid).to.equal('uuid-4')
    expect(card.questions[0].options.map((o: any) => o.id)).to.include('opt_europe')
  })

  it('gives a durable run\'s history, read one message at a time, the card from the call\'s preview on an older answer', () => {
    const bot = unstampedRows().find((m) => m.messageType === 'bot_response')
    const ask = (historyTurns(bot)[0]?.tool_results ?? []).find((r: any) => String(r.tool_name).includes('ask_user_question'))
    expect(JSON.parse(ask!.result).questions[0].uuid).to.equal('uuid-4')
  })

  it('says only that a card was shown when neither a saved card nor a whole preview is there', () => {
    const msgs = unstampedRows().filter((m) => m.messageType !== 'tool_call')
    const part = msgs.find((m) => m.messageType === 'bot_response').parts.find((p: any) => p.type === 'tool_call')
    part.resultPreview = part.resultPreview.slice(0, 40)
    const bot = (formatPreviousConversations(msgs as any) as any[]).find((t) => t.role === 'bot_response')
    // A card cut short cannot be checked for options of records, so neither it nor its summary is sent.
    expect(bot.tool_results[0].result).to.equal('A question card was shown.')
    expect(bot.tool_results[0]).to.not.have.property('result_summary')
  })

  it('adds the saved card as a row of its own when the answer kept no card call', () => {
    const msgs = unstampedRows().map((m) => (m.messageType === 'bot_response' ? { ...m, parts: [] } : m))
    const bot = (formatPreviousConversations(msgs as any) as any[]).find((t) => t.role === 'bot_response')
    expect(bot.tool_results).to.have.length(1)
    expect(JSON.parse(bot.tool_results[0].result)).to.deep.equal(savedCard())
  })

  it('stores the card on the answer of the turn, as the golden transcript records it', () => {
    const bot = rows().find((m) => m.messageType === 'bot_response')
    expect(bot.tools.map((t: any) => t.toolResult)).to.deep.equal([savedCard()])
  })

  // A card longer than a call's result preview (cut at 2000 characters), saved with its expiry.
  const longCard = () => ({
    name: 'ask_user_question',
    questions: [{ uuid: 'q-long', question: 'Which report?', options: Array.from({ length: 6 }, (_, i) => ({ id: `opt_${i}`, label: `${'Report '.repeat(60)}${i}` })) }],
    expiresAt: '2030-01-01T00:00:00.000Z',
  })
  const longCardTurn = (onAnswer: boolean): any[] => {
    const card = longCard()
    return [
      { messageType: 'user_query', content: 'Find the report' },
      { messageType: 'tool_call', content: '', tools: [{ toolName: 'ask_user_question', toolResult: card }] },
      {
        messageType: 'bot_response',
        content: '',
        tools: onAnswer ? [{ toolName: 'ask_user_question', toolResult: card }] : [],
        parts: [{
          type: 'tool_call', toolCallId: 'call-ask', toolName: 'internaltools__ask_user_question', status: 'completed',
          args: '{"questions": []}', resultPreview: JSON.stringify(card).slice(0, 2000), resultSummary: 'Completed successfully',
        }],
      },
    ]
  }
  const askRowsOf = (turns: any[]) =>
    turns.filter((t) => t.role === 'bot_response').flatMap((t) => t.tool_results ?? []).filter((r: any) => String(r.tool_name).includes('ask_user_question'))

  it('sends a card longer than the preview whole, with its expiry, in the history of the next turn', () => {
    const rows = askRowsOf(formatPreviousConversations(longCardTurn(true) as any) as any[])
    expect(rows).to.have.length(1)
    expect(rows[0].tool_id).to.equal('call-ask')
    expect(JSON.parse(rows[0].result)).to.deep.equal(longCard())
    expect(JSON.stringify(longCard()).length).to.be.greaterThan(2000)
  })

  it('gives a durable run\'s history, read one message at a time, the whole card stamped on the answer', () => {
    const bot = longCardTurn(true)[2]
    const rows = askRowsOf(historyTurns(bot))
    expect(rows).to.have.length(1)
    expect(rows[0].tool_id).to.equal('call-ask')
    expect(JSON.parse(rows[0].result)).to.deep.equal(longCard())
  })

  it('leaves an answer saved before cards were stamped on it as it was, read alone', () => {
    // Only the sibling row has the card and the preview is cut short: the call says only that a card was shown.
    const rows = askRowsOf(historyTurns(longCardTurn(false)[2]))
    expect(rows.map((r: any) => r.result)).to.deep.equal(['A question card was shown.'])
    // Read with its siblings, the saved card is found as before.
    const all = askRowsOf(formatPreviousConversations(longCardTurn(false) as any) as any[])
    expect(JSON.parse(all[0].result)).to.deep.equal(longCard())
  })

  it('a history built without a reader\'s access shows no option that names a record', () => {
    const records = {
      name: 'ask_user_question',
      questions: [{ uuid: 'q-r', question: 'Which plan?', options: [{ id: 'o1', label: 'Plan North', recordId: 'rec-north' }] }],
    }
    const msgs = [
      { messageType: 'user_query', content: 'Find the plan' },
      { messageType: 'tool_call', content: '', tools: [{ toolName: 'ask_user_question', toolResult: records }] },
      { messageType: 'bot_response', content: '', tools: [{ toolName: 'ask_user_question', toolResult: records }] },
    ]
    const left = formatPreviousConversations(msgs as any)
    expect(left).to.deep.equal(formatPreviousConversations(msgs as any, NO_RECORD_OPTIONS))
    expect(JSON.stringify(left)).to.not.match(/rec-north|Plan North/)
    expect(historyTurns(msgs[2] as any)).to.deep.equal(historyTurns(msgs[2] as any, NO_RECORD_OPTIONS))
    expect(JSON.stringify(historyTurns(msgs[2] as any))).to.not.match(/rec-north|Plan North/)
  })

  it('gives the saved card to the question call that ran, not to a later one that failed', () => {
    const turn = longCardTurn(true)
    turn[2].parts.push({
      type: 'tool_call', toolCallId: 'call-ask-bad', toolName: 'internaltools__ask_user_question', status: 'failed',
      args: '{"questions": []}', resultPreview: 'invalid questions', resultSummary: 'Failed',
    })
    const rows = askRowsOf(formatPreviousConversations(turn as any) as any[])
    const ran = rows.find((r: any) => r.tool_id === 'call-ask')
    const failed = rows.find((r: any) => r.tool_id === 'call-ask-bad')
    expect(JSON.parse(ran.result)).to.deep.equal(longCard())
    expect(failed.status).to.equal('error')
    expect(failed.result).to.not.contain('q-long')
  })

  it('adds the saved card as a row of its own when every question call of the turn failed', () => {
    const turn = longCardTurn(true)
    turn[2].parts[0].status = 'failed'
    const rows = askRowsOf(formatPreviousConversations(turn as any) as any[])
    expect(rows.find((r: any) => r.tool_id === 'call-ask').status).to.equal('error')
    const card = rows.filter((r: any) => r.status !== 'error')
    expect(card).to.have.length(1)
    expect(JSON.parse(card[0].result)).to.deep.equal(longCard())
  })

  it('checks a reply\'s ids against the cards the history a run reads showed', () => {
    const turns = formatPreviousConversations(rows() as any) as any[]
    const ids = [{ questionUuid: 'uuid-4', optionIds: ['opt_asia_pacific'] }]
    expect(checkedHistoryCardAnswers(turns, ids)).to.deep.equal(ids)
    expect(checkedHistoryCardAnswers(turns, [{ questionUuid: 'uuid-4', optionIds: ['opt_made_up'] }])).to.equal(undefined)
    expect(checkedHistoryCardAnswers(turns, [{ questionUuid: 'uuid-9', optionIds: ['opt_europe'] }])).to.equal(undefined)
    expect(checkedHistoryCardAnswers([], ids)).to.equal(undefined)
    // A call that failed showed no card.
    const failed = turns.map((t) => ({ ...t, tool_results: (t.tool_results ?? []).map((r: any) => ({ ...r, status: 'error' })) }))
    expect(checkedHistoryCardAnswers(failed, ids)).to.equal(undefined)
  })

  it('reads the turn a reply follows back to the question before it', () => {
    const all = [...rows(), { messageType: 'user_query', content: 'Europe' }]
    const { rows: before, reachedStart } = rowsBefore(all, all.length - 1)
    expect(before.map((m) => m.messageType)).to.deep.equal(['tool_call', 'bot_response'])
    expect(reachedStart).to.equal(false)
    expect(isCardReply(all[all.length - 1], before)).to.equal(true)
    expect(rowsBefore(all, 0)).to.deep.equal({ rows: [], reachedStart: true })
  })
})
