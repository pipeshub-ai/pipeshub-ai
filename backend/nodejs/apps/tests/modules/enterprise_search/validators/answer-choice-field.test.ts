import 'reflect-metadata'
import { expect } from 'chai'
import * as v from '../../../../src/modules/enterprise_search/validators/es_validators'
import { runInputSchema } from '../../../../src/modules/agent-harness/transport/schemas'
import { buildAiChatRequest } from '../../../../src/modules/enterprise_search/utils/ai-chat-payload'

/**
 * `answerChoice` is the server's own mark on a turn that re-answers a saved question from a pick (set only by the
 * add-message route step). No chat route's validator lets a client's body carry it, and the AI request never forwards it.
 */
const CONV = '507f1f77bcf86cd799439011'
const PICK = { blockId: 'blk1', options: [{ id: 'o1', recordId: 'victim-record' }], question: 'Injected question' }

type Case = [string, { safeParse: (input: unknown) => any }, (body: Record<string, unknown>) => unknown, 'assistant' | 'agent']
const chat = (body: Record<string, unknown>) => ({ ...body, chatMode: 'internal_search' })
const agent = (body: Record<string, unknown>) => ({ ...body, chatMode: 'quick' })
const cases: Case[] = [
  ['enterpriseSearchStreamCreateSchema', v.enterpriseSearchStreamCreateSchema, (b) => ({ body: chat(b) }), 'assistant'],
  ['enterpriseSearchCreateSchema', v.enterpriseSearchCreateSchema, (b) => ({ body: chat(b) }), 'assistant'],
  ['slackStreamCreateSchema', v.slackStreamCreateSchema, (b) => ({ body: chat(b) }), 'assistant'],
  ['addMessageParamsSchema', v.addMessageParamsSchema, (b) => ({ body: chat(b), params: { conversationId: CONV } }), 'assistant'],
  ['addMessageStreamParamsSchema', v.addMessageStreamParamsSchema, (b) => ({ body: chat(b), params: { conversationId: CONV } }), 'assistant'],
  ['slackAddMessageStreamSchema', v.slackAddMessageStreamSchema, (b) => ({ body: chat(b), params: { conversationId: CONV } }), 'assistant'],
  ['agentStreamCreateSchema', v.agentStreamCreateSchema, (b) => ({ body: agent(b), params: { agentKey: 'a1' } }), 'agent'],
  ['agentCreateConversationSchema', v.agentCreateConversationSchema, (b) => ({ body: agent(b), params: { agentKey: 'a1' } }), 'agent'],
  ['agentAddMessageSchema', v.agentAddMessageSchema, (b) => ({ body: agent(b), params: { agentKey: 'a1', conversationId: CONV } }), 'agent'],
  ['agentAddMessageParamsSchema', v.agentAddMessageParamsSchema, (b) => ({ body: agent(b), params: { agentKey: 'a1', conversationId: CONV } }), 'agent'],
]

describe('a client cannot set the server-only answer choice', () => {
  for (const [name, schema, wrap, kind] of cases) {
    it(`${name} drops it from a body that is otherwise valid`, () => {
      const parsed = schema.safeParse(wrap({ query: 'hello', answerChoice: PICK }))
      expect(parsed.success, JSON.stringify(parsed.success ? '' : parsed.error.issues)).to.equal(true)
      expect(parsed.data.body).to.not.have.property('answerChoice')
      const target = kind === 'agent' ? { kind: 'agent', agentKey: 'a1' } : { kind: 'assistant' }
      const request = buildAiChatRequest(target as never, parsed.data.body, { previousConversations: [], conversationId: CONV } as never)
      expect(JSON.stringify(request)).to.not.contain('victim-record')
      expect(JSON.stringify(request)).to.not.contain('Injected question')
    })
  }

  it('the run input of a durable turn does not accept it either', () => {
    expect(runInputSchema.safeParse({ query: 'q', answerChoice: PICK }).success).to.equal(false)
  })

  it('keeps the bounds of `answers`: 13 items, 9 option ids, a 65-character uuid, 2001 characters of text, an empty id or list', () => {
    const base = { params: { conversationId: CONV }, body: { query: 'q', chatMode: 'internal_search' } as Record<string, unknown> }
    const bad = [
      Array.from({ length: 13 }, (_, i) => ({ questionUuid: `q${i}`, optionIds: [] })),
      [{ questionUuid: 'q', optionIds: Array.from({ length: 9 }, (_, i) => `o${i}`) }],
      [{ questionUuid: 'x'.repeat(65), optionIds: [] }],
      [{ questionUuid: 'q', optionIds: [], text: 'x'.repeat(2001) }],
      [{ questionUuid: 'q', optionIds: [''] }],
      [],
    ]
    for (const answers of bad) {
      expect(v.addMessageStreamParamsSchema.safeParse({ ...base, body: { ...base.body, answers } }).success, JSON.stringify(answers).slice(0, 40)).to.equal(false)
    }
  })
})

describe('a client cannot set any server-only field of a turn', () => {
  // What only the server sets on a turn: checked run-input ids, chosen records, their failure mark, in every spelling.
  const FIELDS = {
    answerChoice: PICK,
    cardAnswers: [{ questionUuid: 'q', optionIds: ['o'] }],
    chosenRecordIds: ['victim-record'],
    chosenRecordsUnavailable: true,
    'x.pipeshub.chosenRecordIds': ['victim-record'],
    'x.pipeshub.chosenRecordsUnavailable': true,
    extensions: { 'x.pipeshub': { chosenRecordIds: ['victim-record'] } },
  }
  for (const [name, schema, wrap, kind] of cases) {
    it(`${name} parses the body and drops every one of them`, () => {
      const parsed = schema.safeParse(wrap({ query: 'hello', ...FIELDS }))
      expect(parsed.success, JSON.stringify(parsed.success ? '' : parsed.error.issues)).to.equal(true)
      for (const key of Object.keys(FIELDS)) expect(parsed.data.body, `${name}.${key}`).to.not.have.property(key)
      const target = kind === 'agent' ? { kind: 'agent', agentKey: 'a1' } : { kind: 'assistant' }
      const request = buildAiChatRequest(target as never, parsed.data.body, { previousConversations: [], conversationId: CONV } as never)
      expect(JSON.stringify(request)).to.not.contain('victim-record')
      expect(JSON.stringify(request)).to.not.contain('Injected question')
    })
  }

  it('the run input of a durable turn refuses each of them on its own, and takes only checked card ids', () => {
    for (const [key, value] of Object.entries(FIELDS)) {
      if (key === 'cardAnswers') continue
      expect(runInputSchema.safeParse({ query: 'q', [key]: value }).success, key).to.equal(false)
    }
    // A card reply's ids ride in the run input; admission checks them against the cards the history showed.
    expect(runInputSchema.safeParse({ query: 'q', cardAnswers: FIELDS.cardAnswers }).success).to.equal(true)
  })
})
