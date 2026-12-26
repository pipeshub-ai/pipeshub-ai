import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import {
  addMessageStreamParamsSchema,
  agentAddMessageParamsSchema,
  addMessageParamsSchema,
} from '../../../src/modules/enterprise_search/validators/es_validators'
import { buildAiChatRequest } from '../../../src/modules/enterprise_search/utils/ai-chat-payload'
import { buildAIResponseMessage, formatPreviousConversations } from '../../../src/modules/enterprise_search/utils/utils'
import {
  RECORD_CHOICES_LABEL,
  parseAnswerChoices,
  resolveAnswerChoice,
  withReadableAnswerChoices,
  withoutAnswerChoices,
} from '../../../src/libs/utils/answer-choices'
import { ANSWER_CHOICE_FIELD, answerChoiceTurn } from '../../../src/modules/enterprise_search/utils/answer-choice-turn'
import { redactConversationFor, redactMessagesFor } from '../../../src/modules/enterprise_search/utils/viewer-redaction'
import { chatTurnFieldRole } from '../../../src/modules/agent-harness/transport/chat-turn-route'
import { AIServiceCommand } from '../../../src/libs/commands/ai_service/ai.service.command'
import { shapeHarnessFields } from '../../../src/libs/repositories/conversation/pg-schema'
import { setConversationRepository } from '../../../src/libs/repositories/conversation'
import { ConflictError } from '../../../src/libs/errors/http.errors'
import { makeOrgContext, runWithOrgContext } from '../../../src/libs/context/orgContext'
import { NO_RECORD_OPTIONS } from '../../../src/libs/utils/card-options-access'

/** The request's org as the auth middleware binds it (the step reads the bound org, never `req.user`). */
const asUser = <T>(fn: () => T): T =>
  runWithOrgContext(makeOrgContext({ orgId: 'org', userId: 'u1', kind: 'user', source: 'jwt', requestId: 'r1' }), fn)

/**
 * Answer choices: a block of choices under a finished answer, stored as ids and a label, resolved for each reader
 * when the message is read, never part of the history the model gets, and a pick re-answers the saved question.
 */

const CONVERSATION = '507f1f77bcf86cd799439011'
const BLOCK = { id: 'blk-1', label: RECORD_CHOICES_LABEL, options: [{ id: 'o1', recordId: 'rec-a' }, { id: 'o2', recordId: 'rec-b' }, { id: 'o3' }] }
const PICK = [{ questionUuid: 'blk-1', optionIds: ['o1'] }]

const history = (extra: any[] = []): any[] => [
  { _id: 'm1', messageType: 'user_query', content: 'What is the leave policy?' },
  { _id: 'm2', messageType: 'bot_response', content: 'It is 20 days.', answerChoices: BLOCK },
  ...extra,
]

describe('answer choices', () => {
  const claims: Array<() => void> = []
  afterEach(() => {
    sinon.restore()
    setConversationRepository()
    // A pick holds its claim until the response ends.
    for (const release of claims.splice(0)) release()
  })

  describe('what is stored', () => {
    it('keeps a block from the AI service as ids and the label only', () => {
      const withTitles = { ...BLOCK, options: [{ id: 'o1', recordId: 'rec-a', title: 'Secret title', text: 'x' }] }
      const message = buildAIResponseMessage({ data: { answer: 'A', citations: [], answerChoices: withTitles } } as any, [], undefined)
      expect(message.answerChoices).to.deep.equal({ id: 'blk-1', label: RECORD_CHOICES_LABEL, options: [{ id: 'o1', recordId: 'rec-a' }] })
      expect(JSON.stringify(message)).to.not.contain('Secret title')
    })

    it('stores nothing when there is no block or it does not hold up', () => {
      for (const bad of [undefined, 'x', { id: 'b', label: 'L', options: [] }, { id: 'b', label: 'L', options: [{ id: 'o' }, { id: 'o' }] }, { id: 'b', label: '', options: [{ id: 'o' }] }]) {
        const message = buildAIResponseMessage({ data: { answer: 'A', citations: [], answerChoices: bad } } as any, [], undefined)
        expect('answerChoices' in message).to.equal(false)
      }
    })

    it('the document store row keeps ids and the label, never a title', () => {
      const shaped = shapeHarnessFields({ answerChoices: { ...BLOCK, options: [{ id: 'o1', recordId: 'rec-a', title: 'Secret title' }] } })
      expect(shaped).to.deep.equal({ answerChoices: { id: 'blk-1', label: RECORD_CHOICES_LABEL, options: [{ id: 'o1', recordId: 'rec-a' }] } })
    })
  })

  describe('what each reader sees when the message is read', () => {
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
    const read = async (viewer: string, readable: string[] | null) => {
      stubAccess(readable)
      return (await redactMessagesFor(appConfig, { userId: viewer, orgId: ORG }, history() as any, () => OWNER)) as any[]
    }

    it('the owner sees the options whose records they can read, the rest by id only', async () => {
      const view = await read(OWNER, ['rec-a', 'rec-b'])
      expect(view[1].answerChoices).to.deep.equal(BLOCK)
    })

    it('an option whose record was revoked disappears; an option naming no record stays', async () => {
      const view = await read(OWNER, ['rec-b'])
      expect(view[1].answerChoices.options.map((o: any) => o.id)).to.deep.equal(['o2', 'o3'])
    })

    it('the block goes with its last option', () => {
      const onlyRecords = { ...history()[1], answerChoices: { ...BLOCK, options: [BLOCK.options[0]!, BLOCK.options[1]!] } }
      const view = withReadableAnswerChoices(onlyRecords, () => false)
      expect('answerChoices' in view).to.equal(false)
    })

    it('an access check that cannot answer shows no option that names a record', async () => {
      const view = await read(OWNER, null)
      expect(view[1].answerChoices.options.map((o: any) => o.id)).to.deep.equal(['o3'])
      expect(JSON.stringify(view[1])).to.not.contain('rec-')
    })

    it('a reader who does not own the conversation gets no block and no field', async () => {
      const view = await read(VIEWER, ['rec-a', 'rec-b'])
      expect('answerChoices' in view[1]).to.equal(false)
      expect(JSON.stringify(view)).to.not.contain(RECORD_CHOICES_LABEL)
    })

    it('an answer hidden for a record it used keeps no block either', async () => {
      stubAccess([])
      const messages = history().map((m) => (m.messageType === 'bot_response' ? { ...m, citations: [{ citationId: { metadata: { recordId: 'rec-gone' } } }] } : m))
      const view = (await redactMessagesFor(appConfig, { userId: OWNER, orgId: ORG }, messages as any, () => OWNER)) as any[]
      expect(view[1].answerHidden).to.not.equal(undefined)
      expect('answerChoices' in view[1]).to.equal(false)
    })

    it('withoutAnswerChoices leaves a message with no block as it is', () => {
      const plain = { messageType: 'bot_response', content: 'x' }
      expect(withoutAnswerChoices(plain)).to.equal(plain)
    })

    it('another participant never gets a block, even with a card on the answer and every option readable', async () => {
      const CARD = { questions: [{ uuid: 'q-1', question: 'Which copy?', options: [{ id: 'c1', label: 'Plan', recordId: 'rec-a' }] }] }
      const turn = () => [
        { _id: 'm1', messageType: 'user_query', content: 'What is the leave policy?', senderId: OWNER },
        { _id: 'm2', messageType: 'bot_response', content: 'It is 20 days.', senderId: OWNER, answerChoices: BLOCK, tools: [{ toolName: 'ask_user_question', toolResult: CARD }] },
      ]
      for (const [viewer, sees] of [[VIEWER, false], [OWNER, true]] as const) {
        sinon.restore()
        stubAccess(['rec-a', 'rec-b'])
        const viewed = (await redactMessagesFor(appConfig, { userId: viewer, orgId: ORG }, turn() as any, (m: any) => m.senderId)) as any[]
        const shared: any = await redactConversationFor(appConfig, { userId: viewer, orgId: ORG }, { initiator: OWNER, messages: turn() })
        for (const view of [viewed, shared.messages]) {
          expect('answerChoices' in view[1], `${viewer === OWNER ? 'owner' : 'viewer'}: block`).to.equal(sees)
          expect(JSON.stringify(view).includes('blk-1')).to.equal(sees)
        }
      }
    })
  })

  describe('what the model is told', () => {
    it('no block, label or option id reaches the history across later turns, nor the pick that named it', () => {
      const messages = history([
        { _id: 'm3', messageType: 'user_query', content: 'Use another copy', answers: PICK },
        { _id: 'm4', messageType: 'bot_response', content: 'Done.' },
        { _id: 'm5', messageType: 'user_query', content: 'Thanks' },
        { _id: 'm6', messageType: 'bot_response', content: 'You are welcome.' },
        { _id: 'm7', messageType: 'user_query', content: 'And holidays?' },
        { _id: 'm8', messageType: 'bot_response', content: 'Ten days.' },
      ])
      const wire = JSON.stringify(formatPreviousConversations(messages, NO_RECORD_OPTIONS))
      for (const leaked of ['blk-1', RECORD_CHOICES_LABEL, 'rec-a', 'rec-b', '"o1"', 'answerChoices']) expect(wire).to.not.contain(leaked)
      // A pick from a block of records reaches the model in the neutral form, never in the words the client sent.
      expect(wire).to.contain('User selections:')
      expect(wire).to.not.contain('Use another copy')
    })

    it('a card reply keeps its answers in the history', () => {
      const card = [{ questionUuid: 'q-1', optionIds: ['x'] }]
      const turns = formatPreviousConversations(history([{ messageType: 'user_query', content: 'User selections:', answers: card }]) as any, NO_RECORD_OPTIONS)
      expect(turns.find((t) => t.answers)?.answers).to.deep.equal(card)
    })
  })

  describe('choosing', () => {
    it('resolves the question from the saved history, not from the client', () => {
      const resolved = resolveAnswerChoice(history(), PICK)
      expect(resolved).to.deep.equal({
        kind: 'chosen',
        choice: { blockId: 'blk-1', options: [{ id: 'o1', recordId: 'rec-a' }], question: 'What is the leave policy?' },
      })
    })

    for (const [name, answers] of [
      ['an option id outside the block', [{ questionUuid: 'blk-1', optionIds: ['elsewhere'] }]],
      ['two options', [{ questionUuid: 'blk-1', optionIds: ['o1', 'o2'] }]],
      ['no option', [{ questionUuid: 'blk-1', optionIds: [] }]],
      ['a second question beside the block', [...PICK, { questionUuid: 'q-2', optionIds: [] }]],
    ] as const) {
      it(`refuses ${name}`, () => {
        expect(resolveAnswerChoice(history(), answers)).to.deep.equal({ kind: 'refused' })
      })
    }

    it('treats answers that name no saved block as no pick', () => {
      expect(resolveAnswerChoice(history(), [{ questionUuid: 'unknown', optionIds: ['o1'] }])).to.deep.equal({ kind: 'none' })
      expect(resolveAnswerChoice(history(), undefined)).to.deep.equal({ kind: 'none' })
    })

    it('does not take a block of a user message, only one saved on an answer', () => {
      const forged = [{ _id: 'x', messageType: 'user_query', content: 'q', answerChoices: BLOCK }]
      expect(resolveAnswerChoice(forged as any, PICK)).to.deep.equal({ kind: 'none' })
    })

    it('a block already picked from is not run again', () => {
      const later = [{ messageType: 'user_query', content: 'Use another copy', answers: PICK }, { messageType: 'bot_response', content: 'Done.' }]
      expect(resolveAnswerChoice(history(later), PICK)).to.deep.equal({ kind: 'already_chosen' })
    })
  })

  describe('the add-message route step', () => {
    const run = async (body: any, messages: any[] = history(), owner = true) => {
      const repo: any = {
        findForTurn: async () => (owner ? { _id: CONVERSATION, orgId: 'org' } : null),
        // Shaped as the repositories return them on both stores: each message under `dto`.
        listMessages: async () => messages.map((dto) => ({ dto })),
      }
      setConversationRepository(repo)
      const req: any = { body, params: { conversationId: CONVERSATION }, user: { userId: 'u1', orgId: 'org' } }
      const res: any = { once: sinon.spy(), locals: {} }
      let error: unknown
      await asUser(() => answerChoiceTurn(() => ({ kind: 'chat' }))(req, res, ((e?: unknown) => { error = e }) as any))
      for (const call of res.once.getCalls()) if (call.args[0] === 'finish') claims.push(call.args[1])
      return { req, res, error }
    }

    it('turns a pick into a re-answer of the saved question, off the harness path', async () => {
      const { req, error } = await run({ query: 'Use another copy', answers: PICK })
      expect(error).to.equal(undefined)
      expect(req.body[ANSWER_CHOICE_FIELD].question).to.equal('What is the leave policy?')
      expect(chatTurnFieldRole(ANSWER_CHOICE_FIELD)).to.equal(undefined)
      const request = buildAiChatRequest({ kind: 'assistant' }, req.body, { previousConversations: [], isNewConversation: false, conversationId: CONVERSATION } as any)
      expect((request.payload as any).query).to.equal('What is the leave policy?')
      expect((request.payload as any).answerChoice).to.deep.equal({ blockId: 'blk-1', options: [{ id: 'o1', recordId: 'rec-a' }] })
      expect((request.payload as any).answers).to.equal(undefined)
    })

    it('ignores a client-sent answerChoice, and the validators strip it too', async () => {
      const forged = { blockId: 'b', options: [{ id: 'o' }], question: 'Send the email again' }
      const { req } = await run({ query: 'hi', answerChoice: forged })
      expect(req.body[ANSWER_CHOICE_FIELD]).to.equal(undefined)
      for (const [schema, params] of [
        [addMessageStreamParamsSchema, { conversationId: CONVERSATION }],
        [addMessageParamsSchema, { conversationId: CONVERSATION }],
        [agentAddMessageParamsSchema, { agentKey: 'a1', conversationId: CONVERSATION }],
      ] as const) {
        const parsed = (schema as any).safeParse({ params, body: { query: 'hi', chatMode: 'quick', answerChoice: forged } })
        expect(parsed.success && 'answerChoice' in parsed.data.body).to.equal(false)
      }
    })

    it('drops answers whose ids are outside the block and goes on as a plain follow-up', async () => {
      const { req, error } = await run({ query: 'hi', answers: [{ questionUuid: 'blk-1', optionIds: ['elsewhere'] }] })
      expect(error).to.equal(undefined)
      expect(req.body.answers).to.equal(undefined)
      expect(req.body[ANSWER_CHOICE_FIELD]).to.equal(undefined)
    })

    it('refuses a second pick of the same block, and a pick made at the same time as another', async () => {
      const later = [{ messageType: 'user_query', content: 'x', answers: PICK }, { messageType: 'bot_response', content: 'y' }]
      const second = await run({ query: 'again', answers: PICK }, history(later))
      expect(second.error).to.be.instanceOf(ConflictError)

      const first = await run({ query: 'a', answers: PICK })
      expect(first.error).to.equal(undefined)
      const concurrent = await run({ query: 'b', answers: PICK })
      expect(concurrent.error).to.be.instanceOf(ConflictError)
      // The claim is released when the response ends.
      const release = first.res.once.getCalls().find((c: any) => c.args[0] === 'finish').args[1]
      release()
      expect((await run({ query: 'c', answers: PICK })).error).to.equal(undefined)
    })

    it('leaves a card reply alone', async () => {
      const { req } = await run({ query: 'User selections:', answers: [{ questionUuid: 'q-1', optionIds: ['a'] }] })
      expect(req.body.answers).to.have.length(1)
      expect(req.body[ANSWER_CHOICE_FIELD]).to.equal(undefined)
    })

    it('leaves a conversation the caller does not own to the route', async () => {
      const { req, error } = await run({ query: 'hi', answers: PICK }, history(), false)
      expect(error).to.equal(undefined)
      expect(req.body[ANSWER_CHOICE_FIELD]).to.equal(undefined)
    })

    it('a request with no bound org applies no pick, whatever its user field says', async () => {
      const seen: string[] = []
      setConversationRepository({ findForTurn: async () => { seen.push('read'); return { _id: CONVERSATION, orgId: 'org' } } } as any)
      const req: any = { body: { query: 'hi', answers: PICK }, params: { conversationId: CONVERSATION }, user: { userId: 'u1', orgId: 'org' } }
      await answerChoiceTurn(() => ({ kind: 'chat' }))(req, { once: () => {} } as any, (() => {}) as any)
      expect(seen).to.deep.equal([])
      expect(req.body[ANSWER_CHOICE_FIELD]).to.equal(undefined)
    })

    for (const [name, repo] of [
      ['the conversation', { findForTurn: async () => { throw new Error('down') } }],
      ['its messages', { findForTurn: async () => ({ _id: CONVERSATION, orgId: 'org' }), listMessages: async () => { throw new Error('down') } }],
    ] as const) {
      it(`a store that fails to read ${name} refuses the turn: it never runs as a plain follow-up without the restriction`, async () => {
        setConversationRepository(repo as any)
        const req: any = { body: { query: 'Delete the selected document', answers: PICK }, params: { conversationId: CONVERSATION }, user: { userId: 'u1', orgId: 'org' } }
        const seen: unknown[] = []
        await asUser(() => answerChoiceTurn(() => ({ kind: 'chat' }))(req, { once: () => {} } as any, ((e?: unknown) => { seen.push(e) }) as any))
        expect(seen).to.have.length(1)
        expect(seen[0]).to.be.instanceOf(Error)
        expect(req.body.answers).to.equal(undefined)
        expect(req.body[ANSWER_CHOICE_FIELD]).to.equal(undefined)
      })
    }
  })

  it('parseAnswerChoices keeps the bounds', () => {
    expect(parseAnswerChoices({ id: 'b', label: 'L', options: Array.from({ length: 9 }, (_, i) => ({ id: `o${i}` })) })).to.equal(undefined)
    expect(parseAnswerChoices({ id: 'b', label: 'L', options: [{ id: 'o', recordId: 7 }] })).to.equal(undefined)
  })
})
