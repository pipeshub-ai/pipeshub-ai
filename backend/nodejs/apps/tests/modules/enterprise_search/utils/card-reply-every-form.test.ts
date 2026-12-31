import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import {
  includableRows,
  readerView,
  resetVisibility,
  type Reader,
  type ReaderRow,
  type ReaderSession,
  type VisibilityDeps,
} from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { VerdictStore } from '../../../../src/modules/enterprise_search/services/conversation/privacy/verdict-store'
import { redactMessagesFor } from '../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'
import {
  answersACard,
  CARD_ANSWER_FIELDS,
  RECORD_CHOICE_QUESTION,
  storedCardReply,
} from '../../../../src/libs/utils/card-options-access'
import { MESSAGE_LABEL_FIELDS } from '../../../../src/libs/repositories/conversation/message-label-fields'
import { buildUserQueryMessage, keptCardReply } from '../../../../src/modules/enterprise_search/utils/utils'

/**
 * A reply to a question card or to a block of answer choices is its author's: whatever form it was stored in, every
 * other reader, and every other person's model, gets only that it was answered, with no option id and no `answers`.
 * Each view (the reader view, the model history, the per-record view) reads the reply by the same test.
 */

const ORG = '0a0a0a0a0a0a0a0a0a0a0a0a'
const CHAT = '0b0b0b0b0b0b0b0b0b0b0b0b'
const OWNER = '0c0c0c0c0c0c0c0c0c0c0c0c'
const OTHER = '0d0d0d0d0d0d0d0d0d0d0d0d'
const T1 = new Date('2026-10-02T10:00:00Z')
const PICKED = 'PICKED-LABEL-7f3a'
const appConfig: any = { aiBackend: 'http://localhost:8000', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' }

const session: ReaderSession = {
  _id: CHAT,
  orgId: ORG,
  userId: OWNER,
  sharedWith: [{ userId: OTHER, accessLevel: 'write', addedAt: new Date('2026-10-01T10:00:00Z') }],
}
const reader = (userId: string): Reader => ({ userId, orgId: ORG })

let n = 0
const nextId = (): string => (++n).toString(16).padStart(24, '0')
type Row = ReaderRow & Record<string, unknown>
const row = (over: Record<string, unknown>): Row => ({
  _id: nextId(),
  sessionId: CHAT,
  orgId: ORG,
  authorUserId: OWNER,
  createdAt: T1,
  ...over,
})

const deps = (rows: ReaderRow[], labelRule: boolean): Partial<VisibilityDeps> => {
  const store = new Map(rows.map((r) => [String(r._id), r]))
  return {
    readable: async (_who, ids) => ({
      readable: new Set<string>(),
      asked: new Set(ids),
      deleted: new Set<string>(),
      failed: false,
      validUntil: Date.now() + 30_000,
    }),
    labels: async (_org, ids) => new Map(ids.flatMap((id) => (store.has(id) ? [[id, store.get(id) as ReaderRow]] : []))),
    audiences: async (_org: string, ids: readonly string[]) => new Map(ids.map((id) => [id, 0])),
    runs: async () => [],
    canUseAgent: async () => false,
    canReadConversation: async () => undefined,
    canReadProject: async () => undefined,
    isServiceAgent: async () => false,
    sharedText: (text: string) => text,
    switchAt: async () => T1.getTime() - 1,
    labelRule: async () => labelRule,
    store: new VerdictStore(),
  } as Partial<VisibilityDeps>
}

/** A turn that asked something, and the reply to it in the form under test. */
interface Form {
  name: string
  turn: () => { asked: Row[]; reply: Row; ids: string[] }
}

const cardRow = (questions: unknown[]): Row =>
  row({ messageType: 'tool_call', content: '', tools: [{ toolName: 'ask_user_question', toolResult: { questions } }] })
// An answer that read nothing (`sourcesRead` stored, empty): its own verdict needs no store read.
const blockRow = (options: Array<{ id: string; recordId?: string }>): Row =>
  row({ messageType: 'bot_response', content: 'Which one?', sourcesRead: null, answerChoices: { id: 'blk-1', label: 'Pick one', options } })

const FORMS: Form[] = [
  {
    name: 'a question card reply bound to its card',
    turn: () => {
      const card = cardRow([{ uuid: 'q-1', question: 'Which plan?', options: [{ id: 'q1-o1', label: 'A' }, { id: 'q1-o2', label: PICKED }] }])
      const reply = row({
        messageType: 'user_query',
        content: `User selections:\n1. "Which plan?" → ${PICKED}`,
        answersCard: card._id,
        answers: [{ questionUuid: 'q-1', optionIds: ['q1-o2'] }],
      })
      return { asked: [row({ messageType: 'user_query', content: 'Plan it' }), card], reply, ids: ['q1-o2'] }
    },
  },
  {
    name: 'a question card reply with ids and no binding',
    turn: () => {
      const card = cardRow([{ uuid: 'q-2', question: 'Which plan?', options: [{ id: 'q2-o1', label: PICKED }] }])
      const reply = row({
        messageType: 'user_query',
        content: `User selections:\n1. "Which plan?" → ${PICKED}`,
        answers: [{ questionUuid: 'q-2', optionIds: ['q2-o1'] }],
      })
      return { asked: [row({ messageType: 'user_query', content: 'Plan it' }), card], reply, ids: ['q2-o1'] }
    },
  },
  {
    name: 'an answer-choice pick, stored as its label with ids',
    turn: () => {
      const block = blockRow([{ id: 'ac-o1' }, { id: 'ac-o2' }])
      const reply = row({ messageType: 'user_query', content: PICKED, answers: [{ questionUuid: 'blk-1', optionIds: ['ac-o2'] }] })
      return { asked: [row({ messageType: 'user_query', content: 'Summarise' }), block], reply, ids: ['ac-o2'] }
    },
  },
  {
    name: 'a pick of records, stored as its option number with ids',
    turn: () => {
      const block = blockRow([{ id: 'rp-o1', recordId: 'rec-1' }, { id: 'rp-o2', recordId: 'rec-2' }])
      const reply = row({ messageType: 'user_query', content: 'Option 2', answers: [{ questionUuid: 'blk-1', optionIds: ['rp-o2'] }] })
      return { asked: [row({ messageType: 'user_query', content: 'Summarise' }), block], reply, ids: ['rp-o2'] }
    },
  },
  {
    name: 'a typed answer to an open card, stored as its words with no ids',
    turn: () => {
      const card = cardRow([{ uuid: 'q-3', question: 'Which region?', options: [{ id: 'q3-o1', label: PICKED }] }])
      const reply = row({ messageType: 'user_query', content: PICKED, openCardReply: true })
      return { asked: [row({ messageType: 'user_query', content: 'Plan it' }), card], reply, ids: [] }
    },
  },
  {
    name: 'a typed answer bound to its card, stored after the card expired',
    turn: () => {
      const card = cardRow([{ uuid: 'q-5', question: 'Which region?', options: [{ id: 'q5-o1', label: PICKED }] }])
      const reply = row({ messageType: 'user_query', content: PICKED, answersCard: card._id, openCardReply: false })
      return { asked: [row({ messageType: 'user_query', content: 'Plan it' }), card], reply, ids: [] }
    },
  },
  {
    name: "an approval card's decision",
    turn: () => ({
      asked: [row({ messageType: 'user_query', content: 'Send it' })],
      reply: row({ messageType: 'user_query', content: 'Tool approval: allow' }),
      ids: [],
    }),
  },
]

const PLACEHOLDERS = [
  'Answered a question from the assistant.',
  'User selections:\nAnswered a question from the assistant.',
  'Tool approval:\nAnswered a question from the assistant.',
]

const stubAccess = (): void => {
  sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
    if (this.uri.endsWith('/chat/records/access')) return { statusCode: 200, data: { accessible: [] }, msg: '' } as any
    return { statusCode: 200, data: {}, msg: '' } as any
  })
}

const byId = (rows: Row[], id: unknown): Row => rows.find((r) => String(r._id) === String(id)) as Row

/** Every view a reader other than the reply's author gets of `rows`: the reply as each returns it. */
const othersViews = async (rows: Row[], reply: Row): Promise<Array<[string, Row]>> => {
  const out: Array<[string, Row]> = []
  for (const labelRule of [true, false]) {
    const view = await readerView(reader(OTHER), session, rows, {
      deps: deps(rows, labelRule),
      member: true,
      perRecordView: async (list) => list,
      // Nothing here waits on an answer: a short deadline keeps a check that waits out its deadline quick.
      timeoutMs: 50,
    })
    out.push([`reader view, labels ${labelRule ? 'on' : 'off'}`, byId(view.rows as Row[], reply._id)])
    const history = await includableRows(reader(OTHER), session, rows, { deps: deps(rows, labelRule) })
    out.push([`model history, labels ${labelRule ? 'on' : 'off'}`, byId(history as Row[], reply._id)])
  }
  const owner = (m: Row): string => String(m.authorUserId)
  for (const cardsOnly of [true, false]) {
    // The same short deadline: the labels this view reads come from a store the unit run does not have.
    const redacted = await redactMessagesFor(appConfig, { userId: OTHER, orgId: ORG }, rows as any, owner as any, { cardsOnly, timeoutMs: 50 })
    out.push([`per-record view${cardsOnly ? ', cards only' : ''}`, byId(redacted as Row[], reply._id)])
  }
  return out
}

/** What must never reach another reader of a reply: its `answers`, its option ids, and the words of its pick. */
const assertWithheld = (where: string, got: Row, ids: string[], content: unknown): void => {
  expect(got, where).to.not.equal(undefined)
  expect(got, where).to.not.have.property('answers')
  const wire = JSON.stringify(got)
  expect(wire, where).to.not.include('optionIds')
  expect(wire, where).to.not.include(PICKED)
  for (const id of ids) expect(wire, where).to.not.include(id)
  expect(got.content, where).to.not.equal(content)
  expect(['', ...PLACEHOLDERS], where).to.include(got.content)
}

describe('a reply to a card or a block of answer choices, in every stored form', () => {
  afterEach(() => {
    sinon.restore()
    resetVisibility()
  })

  for (const form of FORMS) {
    it(`${form.name}: the one test reads it as an answer to a card`, () => {
      expect(answersACard(form.turn().reply)).to.equal(true)
    })

    it(`${form.name}: another reader and their model get only that it was answered`, async function () {
      this.timeout(60_000)
      stubAccess()
      const { asked, reply, ids } = form.turn()
      const rows = [...asked, reply]
      for (const [where, got] of await othersViews(rows, reply)) assertWithheld(where, got, ids, reply.content)
    })

    it(`${form.name}: its author gets the pick and its ids`, async () => {
      stubAccess()
      const { asked, reply } = form.turn()
      const rows = [...asked, reply]
      const view = await readerView(reader(OWNER), session, rows, { deps: deps(rows, true), member: true, perRecordView: async (l) => l })
      const own = byId(view.rows as Row[], reply._id)
      expect(own.content).to.equal(reply.content)
      if (reply.answers !== undefined) expect(own.answers).to.deep.equal(reply.answers)
      const redacted = await redactMessagesFor(appConfig, { userId: OWNER, orgId: ORG }, rows as any, ((m: Row) => String(m.authorUserId)) as any, { cardsOnly: true })
      if (reply.answers !== undefined) expect(byId(redacted as Row[], reply._id).answers).to.deep.equal(reply.answers)
    })
  }

  it('text typed after a card that expired (`openCardReply: false`) is a request of its own: every reader reads it', async function () {
    this.timeout(60_000)
    stubAccess()
    const card = cardRow([{ uuid: 'q-4', question: 'Which region?', options: [{ id: 'q4-o1', label: 'Europe' }] }])
    const typed = 'And what about the budget?'
    const reply = row({ messageType: 'user_query', content: typed, openCardReply: false })
    expect(answersACard(reply)).to.equal(false)
    for (const [where, got] of await othersViews([row({ messageType: 'user_query', content: 'Plan it' }), card, reply], reply)) {
      expect(got.content, where).to.equal(typed)
    }
  })

  it('a question at a page whose earlier turn could not be read is hidden, unless it was stored as a request of its own', async function () {
    this.timeout(60_000)
    stubAccess()
    const typed = 'And what about the budget?'
    const view = async (over: Record<string, unknown>) => {
      const first = row({ messageType: 'user_query', content: typed, ...over })
      const [seen] = await redactMessagesFor(appConfig, { userId: OTHER, orgId: ORG }, [first] as any,
        ((m: Row) => String(m.authorUserId)) as any, { leadUnknown: true })
      return (seen as Row).content
    }
    expect(await view({ openCardReply: false }), 'stored as a request').to.equal(typed)
    expect(await view({}), 'undecided: may be a reply').to.equal('')
    expect(await view({ openCardReply: true }), 'the card\'s reply').to.equal('')
  })

  describe('the fields a writer sets on a card answer are the ones the test reads', () => {
    it('names each field, and a row carrying any one of them answers a card', () => {
      expect([...CARD_ANSWER_FIELDS]).to.have.members(['answersCard', 'answers', 'openCardReply'])
      const answering: Record<(typeof CARD_ANSWER_FIELDS)[number], unknown> = {
        answersCard: 'card-1',
        answers: [{ questionUuid: 'q-1', optionIds: ['o-1'] }],
        openCardReply: true,
      }
      for (const field of CARD_ANSWER_FIELDS) {
        expect(answersACard({ messageType: 'user_query', content: 'Europe', [field]: answering[field] }), field).to.equal(true)
      }
    })

    it('the label read the share check uses reads every one of them', () => {
      for (const field of CARD_ANSWER_FIELDS) expect(MESSAGE_LABEL_FIELDS as readonly string[], field).to.include(field)
    })

    it('a stored question gains no field for a card answer beyond the list', () => {
      const plain = buildUserQueryMessage('Europe')
      const answered = buildUserQueryMessage('Europe', undefined, undefined, undefined, undefined, { openCardReply: true }, undefined, [
        { questionUuid: 'q-1', optionIds: ['o-1'] },
      ])
      const added = Object.keys(answered).filter((k) => !(k in plain))
      expect(added.every((k) => (CARD_ANSWER_FIELDS as readonly string[]).includes(k)), added.join(',')).to.equal(true)
      expect(answersACard(answered)).to.equal(true)
    })

    it('what keptCardReply decides for a reply is the query and fields from the list', () => {
      // Fails to compile when keptCardReply returns a field the list does not name.
      type Extra = Exclude<keyof Awaited<ReturnType<typeof keptCardReply>>, 'query' | (typeof CARD_ANSWER_FIELDS)[number]>
      const covered: [Extra] extends [never] ? true : false = true
      expect(covered).to.equal(true)
    })
  })

  it('a pick of records is stored in the neutral form, never with the words the client sent', () => {
    const block = blockRow([{ id: 'rp-o1', recordId: 'rec-1' }, { id: 'rp-o2', recordId: 'rec-2' }])
    const messages = [row({ messageType: 'user_query', content: 'Summarise' }), block]
    const kept = [{ questionUuid: 'blk-1', optionIds: ['rp-o2'] }]
    for (const sent of [PICKED, `User selections:\n1. "Pick one" → ${PICKED}`]) {
      const stored = storedCardReply(messages as any, sent, kept)
      expect(stored, sent).to.equal(`User selections:\n1. "${RECORD_CHOICE_QUESTION}" → Option 2`)
      expect(stored, sent).to.not.include(PICKED)
    }
  })

  it('no generated reply shape lets `answers` or a picked option id reach another reader', async function () {
    // Some shapes wait out the record check's deadline: the views are slow, not stuck.
    this.timeout(300_000)
    // A fixed generator: every run checks the same shapes.
    let seed = 7
    const rand = (k: number): number => {
      seed = (seed * 1103515245 + 12345) % 2147483648
      return seed % k
    }
    const contents = [
      `User selections:\n1. "Which?" → ${PICKED}`,
      `\x1c User selections:\n1. "Which?" → ${PICKED}`,
      'Tool approval: deny',
      ' Tool approval:\tallow ',
      PICKED,
      'Option 3',
    ]
    for (let i = 0; i < 60; i += 1) {
      const pick = `pick-${i}-${rand(1000)}`
      const before =
        rand(3) === 0
          ? cardRow([{ uuid: `q-${i}`, question: 'Which?', options: [{ id: pick, label: PICKED }] }])
          : rand(2) === 0
            ? blockRow([{ id: pick, ...(rand(2) === 0 ? { recordId: `rec-${i}` } : {}) }, { id: `other-${i}` }])
            : row({ messageType: 'bot_response', content: 'Plain answer.', sourcesRead: null })
      // Ids; or none, typed while the card was open; or none, bound to its card though stored as typed after it expired.
      const form = rand(3)
      const reply = row({
        messageType: 'user_query',
        content: contents[rand(contents.length)],
        ...((form === 2 || rand(2) === 0) && { answersCard: before._id }),
        ...(form === 0
          ? { answers: [{ questionUuid: rand(2) === 0 ? 'blk-1' : `q-${i}`, optionIds: [pick] }] }
          : form === 1
            ? { openCardReply: true }
            : { openCardReply: false }),
      })
      const rows = [row({ messageType: 'user_query', content: 'Start' }), before, reply]
      stubAccess()
      for (const [where, got] of await othersViews(rows, reply)) {
        const label = `shape ${i} ${where}`
        expect(got, label).to.not.have.property('answers')
        expect(JSON.stringify(got), label).to.not.include(pick)
        expect(JSON.stringify(got), label).to.not.include('optionIds')
        expect(JSON.stringify(got), label).to.not.include(PICKED)
      }
      sinon.restore()
      resetVisibility()
    }
  })
})
