import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import {
  historyCardAccess,
  historyForModel,
  newReadable,
} from '../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { formatPreviousConversations, historyTurns } from '../../../../src/modules/enterprise_search/utils/utils'
import { asHistory } from '../../../../src/libs/repositories/agent-harness/history-source/mongo'
import {
  NO_RECORD_OPTIONS,
  readableHistoryToolResults,
  recordOptionsReadableBy,
  storedCardReply,
  withReadableCardOptions,
} from '../../../../src/libs/utils/card-options-access'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'
import { AuthTokenService } from '../../../../src/libs/services/authtoken.service'

/**
 * Card options that name a record, attacked from every side model history and the reader's view have: the reply
 * after the card, two readers at once, malformed record ids, predicates that misbehave, cards cut short or held in odd
 * shapes, the call's summary and arguments, and question-level text. A record's title is never stored in a card or a
 * reply and never rendered from a stored copy, so no title below may reach a model or a view, whoever reads.
 */
const appConfig: any = { aiBackend: 'http://localhost:8000', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' }
const OWNER = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const OTHER = 'eeeeeeeeeeeeeeeeeeeeeeee'
const ORG = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const ORG2 = 'ffffffffffffffffffffffff'
const LOST = 'rec-lost'
const LOST_TITLE = 'Withdrawn planning memo'
const KEPT_TITLE = 'Public plan'

const cardWith = (options: any[], uuid = 'q-1', extra: Record<string, unknown> = {}) => ({
  name: 'ask_user_question',
  questions: [{ uuid, question: 'Which copy?', options, ...extra }],
  expiresAt: '2099-01-01T00:00:00Z',
})
const card = cardWith([
  { id: 'o1', label: LOST_TITLE, recordId: LOST },
  { id: 'o2', label: KEPT_TITLE, recordId: 'rec-ok' },
])
const askPart = (preview?: string, summary = '', id = 'c1', args?: string) => ({
  type: 'tool_call',
  toolCallId: id,
  toolName: 'internaltools__ask_user_question',
  status: 'completed',
  ...(summary ? { resultSummary: summary } : {}),
  ...(preview !== undefined ? { resultPreview: preview } : {}),
  ...(args !== undefined ? { args } : {}),
})
const turn = (answer: any, extra: any[] = []): any[] => [
  { _id: 'm1', seq: 0, messageType: 'user_query', content: 'Find the plan' },
  { _id: 'm2', seq: 1, messageType: 'bot_response', content: 'Which copy?', ...answer },
  ...extra,
]
/** The scoped token, stubbed to name its reader: `tok|<userId>|<orgId>`. */
const tokenStub = () =>
  sinon.stub(AuthTokenService.prototype, 'generateScopedToken').callsFake((p: any) => `tok|${p.userId}|${p.orgId}`)
const readerOf = (auth: string): { userId: string; orgId: string } => {
  const [, userId, orgId] = auth.replace(/^Bearer /, '').split('|')
  return { userId: userId!, orgId: orgId! }
}
const bodyIds = (body: unknown): string[] => {
  const parsed = typeof body === 'string' ? JSON.parse(body) : body
  return (parsed as { recordIds?: string[] } | undefined)?.recordIds ?? []
}
/** Access per user: the stub answers from the token's user, so two concurrent readers get their own answers. */
const stubAccessBy = (byUser: Record<string, string[] | 'down'>, delayMs: Record<string, number> = {}) => {
  tokenStub()
  return sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
    if (!this.uri.endsWith('/chat/records/access')) return { statusCode: 200, data: {}, msg: '' } as any
    const user = readerOf(this.headers?.Authorization ?? this.headers?.authorization ?? '').userId
    const ids = bodyIds(this.body)
    await new Promise((r) => setTimeout(r, delayMs[user] ?? 0))
    const readable = byUser[user]
    if (readable === undefined || readable === 'down') return { statusCode: 503, data: {}, msg: '' } as any
    return { statusCode: 200, data: { accessible: ids.filter((i) => readable.includes(i)), accessibleUrls: [] }, msg: '' } as any
  })
}
const kernel = async (messages: any[], userId = OWNER, orgId = ORG) => {
  const memo = newReadable()
  const kept = await historyForModel(appConfig, { userId, orgId }, messages, memo, { agentKey: undefined, ownerId: userId })
  return formatPreviousConversations(kept as any, historyCardAccess(memo))
}
const durable = (messages: any[]) => messages.map((m) => asHistory(m))
const wire = (x: unknown) => JSON.stringify(x)
/** Whether a wired history or view holds option `id`, as an object or inside a card stored as JSON text. */
const hasOption = (w: string, id: string): boolean => w.includes(`"id":"${id}"`) || w.includes(`\\"id\\":\\"${id}\\"`)
const stamped = (c: unknown) => ({ tools: [{ toolName: 'ask_user_question', toolResult: c }] })

describe('card options that name a record, in model history and the reader view, under attack', () => {
  afterEach(() => sinon.restore())

  describe('the reply that follows a record-option card', () => {
    // A client used to send `User selections:` with the picked option's label; a record option's label was its title.
    const reply = {
      _id: 'm3', seq: 2, messageType: 'user_query',
      content: `User selections:\n1. "Which copy?" → ${LOST_TITLE}`,
      answers: [{ questionUuid: 'q-1', optionIds: ['o1'] }],
    }
    it('live route: once the reader lost the record, neither the card nor the reply names it to the model', async () => {
      stubAccessBy({ [OWNER]: ['rec-ok'] })
      const w = wire(await kernel(turn(stamped(card), [reply])))
      expect(w, 'card option of the lost record').to.not.match(/"label":"Withdrawn planning memo"/)
      expect(w, 'the reply text names the lost record').to.not.contain(LOST_TITLE)
      expect(w, 'the reply still says a choice was made').to.contain('a choice was made')
    })
    it('history building alone reads the reply from its ids, with no view check run first', () => {
      const w = wire(formatPreviousConversations(turn(stamped(card), [reply]) as any, recordOptionsReadableBy((id) => id === 'rec-ok')))
      expect(w, 'the reply text names the lost record').to.not.contain(LOST_TITLE)
      expect(w, 'the reply still says a choice was made').to.contain('a choice was made')
    })
    it('live route: a reply typed without ids after a record card is not read for a title either', async () => {
      stubAccessBy({ [OWNER]: ['rec-ok', LOST] })
      const typed = { _id: 'm3', seq: 2, messageType: 'user_query', content: `User selections:\n1. "Which copy?" → ${LOST_TITLE}` }
      expect(wire(await kernel(turn(stamped(card), [typed])))).to.not.contain(LOST_TITLE)
    })
    it('the reply the server stores after a record card is neutral, and the durable import of it names no record', () => {
      const saved = turn(stamped(card))
      const stored = storedCardReply(saved, reply.content, reply.answers)
      expect(stored).to.not.contain(LOST_TITLE)
      expect(stored).to.equal('User selections:\n1. "Several documents match. Which one should I use?" → Option 1')
      const w = wire(durable([...saved, { ...reply, content: stored }]))
      expect(w, 'the durable import names the lost record').to.not.contain(LOST_TITLE)
      expect(w).to.not.contain(KEPT_TITLE)
    })
    it('a stored reply whose ids did not check, after a record card, keeps no word of the client text', () => {
      const saved = turn(stamped(card))
      const stored = storedCardReply(saved, reply.content, undefined)
      expect(stored).to.equal('User selections:\n1. "Several documents match. Which one should I use?" → a choice was made')
    })
    it('words the person typed after a record card, with no ids and no card prefix, are theirs and are kept', () => {
      expect(storedCardReply(turn(stamped(card)), 'neither, use last year', undefined)).to.equal('neither, use last year')
    })
  })

  describe('a memo is one reader\'s', () => {
    it('two readers at once (different users, one org): each history keeps only the options that reader can read', async () => {
      stubAccessBy({ [OWNER]: ['rec-ok'], [OTHER]: [LOST, 'rec-ok'] }, { [OWNER]: 30, [OTHER]: 0 })
      const msgs = turn(stamped(card))
      const [a, b] = await Promise.all([kernel(msgs, OWNER), kernel(msgs, OTHER)])
      expect(wire(a)).to.not.contain(LOST)
      expect(wire(a)).to.contain('rec-ok')
      expect(wire(b)).to.contain(LOST)
      for (const w of [wire(a), wire(b)]) {
        expect(w, 'a title is rendered from a stored copy').to.not.contain(LOST_TITLE)
        expect(w).to.not.contain(KEPT_TITLE)
      }
    })
    it('the same user id in another org gets that org\'s check (no shared memo)', async () => {
      const calls: string[] = []
      tokenStub()
      sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
        const p = readerOf(String(this.headers?.Authorization ?? this.headers?.authorization ?? ''))
        calls.push(p.orgId)
        const ids = bodyIds(this.body)
        return { statusCode: 200, data: { accessible: p.orgId === ORG ? ids : [], accessibleUrls: [] }, msg: '' } as any
      })
      const msgs = turn(stamped(card))
      const [a, b] = await Promise.all([kernel(msgs, OWNER, ORG), kernel(msgs, OWNER, ORG2)])
      expect(wire(a)).to.contain(LOST)
      expect(wire(b)).to.not.contain(LOST)
      expect(wire(b)).to.not.contain('rec-ok')
      expect(calls.sort()).to.deep.equal([ORG, ORG2].sort())
    })
    it('a memo handed to another history is still only the set its own check filled', async () => {
      stubAccessBy({ [OTHER]: [LOST, 'rec-ok'] })
      const memo = newReadable()
      await historyForModel(appConfig, { userId: OTHER, orgId: ORG }, turn(stamped(card)), memo, { agentKey: undefined, ownerId: OTHER })
      // A memo is a plain object: only the call sites keep memos apart (`history-paths.guard.test.ts`).
      const reused = wire(formatPreviousConversations(turn(stamped(card)) as any, historyCardAccess(memo)))
      expect(reused).to.contain(LOST)
      expect(reused).to.not.contain(LOST_TITLE)
    })
    it('a record the memo never asked about is unreadable, whatever else the memo holds', () => {
      const memo = newReadable()
      expect(historyCardAccess(memo).readable('rec-never-asked')).to.equal(false)
      memo.ids.add('rec-ok')
      expect(historyCardAccess(memo).readable('rec-ok')).to.equal(true)
      expect(historyCardAccess(memo).readable(LOST)).to.equal(false)
    })
    it('a card held only in a question-call part is asked about, so an unasked record is never shown', async () => {
      const asked: string[][] = []
      tokenStub()
      sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
        if (!this.uri.endsWith('/chat/records/access')) return { statusCode: 200, data: {}, msg: '' } as any
        asked.push(bodyIds(this.body))
        return { statusCode: 200, data: { accessible: bodyIds(this.body).filter((i) => i === 'rec-ok'), accessibleUrls: [] }, msg: '' } as any
      })
      const w = wire(await kernel(turn({ parts: [askPart(JSON.stringify(card))] })))
      expect(asked.flat(), 'the part-only card was never checked').to.include.members([LOST, 'rec-ok'])
      expect(w).to.not.contain(LOST)
      expect(w).to.contain('rec-ok')
    })
  })

  describe('malformed record ids', () => {
    const odd: Array<[string, unknown]> = [
      ['number', 12345], ['true', true], ['object', { id: LOST }], ['array', [LOST]], ['empty', ''],
      ['spaces', '   '], ['long', 'x'.repeat(5000)], ['proto', '__proto__'], ['constructor', 'constructor'],
      ['NaN', Number.NaN], ['null (a NaN after a JSON round trip)', null],
    ]
    for (const [name, id] of odd) {
      it(`an option whose recordId is ${name} is not shown to the model (live route, durable import)`, async () => {
        stubAccessBy({ [OWNER]: ['rec-ok'] })
        const c = cardWith([{ id: 'o1', label: LOST_TITLE, recordId: id }, { id: 'o2', label: KEPT_TITLE }])
        const k = wire(await kernel(turn(stamped(c))))
        const d = wire(durable(turn(stamped(c))))
        expect(k).to.not.contain(LOST_TITLE)
        expect(d).to.not.contain(LOST_TITLE)
        expect(hasOption(k, 'o2'), 'the option that names no record is kept').to.equal(true)
        expect(hasOption(k, 'o1')).to.equal(false)
      })
    }
    it('an empty id is never handed to the predicate, even one that reads everything', () => {
      const asked: string[] = []
      const access = recordOptionsReadableBy((id) => {
        asked.push(id)
        return true
      })
      const c = cardWith([{ id: 'o1', label: LOST_TITLE, recordId: '' }, { id: 'o2', label: KEPT_TITLE, recordId: 'rec-ok' }])
      const w = wire(formatPreviousConversations(turn(stamped(c)) as any, access))
      expect(asked).to.not.include('')
      expect(hasOption(w, 'o1')).to.equal(false)
      expect(hasOption(w, 'o2')).to.equal(true)
    })
  })

  describe('predicates that misbehave', () => {
    const preds: Array<[string, (id: string) => any]> = [
      ['throws', () => { throw new Error('boom') }], ['string true', () => 'true'], ['one', () => 1],
      ['promise', () => Promise.resolve(true)], ['boxed', () => new Boolean(true)], ['undefined', () => undefined],
      // eslint-disable-next-line @typescript-eslint/only-throw-error -- the case under test throws a value that is not an Error
      ['throws a non-error', () => { throw 'x' }],
    ]
    for (const [name, p] of preds) {
      it(`a predicate that ${name} counts as unreadable`, () => {
        const access = recordOptionsReadableBy(p as any)
        const w = wire(formatPreviousConversations(turn(stamped(card)) as any, access))
        expect(w).to.not.contain(LOST)
        expect(w).to.not.contain('rec-ok')
        const view = withReadableCardOptions({ messageType: 'bot_response', ...stamped(card) }, p as any)
        expect(wire(view)).to.not.contain(LOST)
        expect(wire(view)).to.not.contain(LOST_TITLE)
      })
    }
    it('a raw CardOptionAccess object (not built by recordOptionsReadableBy) that throws: the history build does not fail open', () => {
      const access = { readable: () => { throw new Error('boom') }, unchecked: () => false }
      let w: string
      try { w = wire(formatPreviousConversations(turn(stamped(card)) as any, access)) } catch { w = 'threw' }
      expect(w).to.not.contain(LOST_TITLE)
    })
  })

  describe('cards cut short or held in odd shapes', () => {
    const whole = JSON.stringify(card)
    const shapes: Array<[string, string, string]> = [
      ['cut, with a summary', whole.slice(0, whole.indexOf(LOST_TITLE) + LOST_TITLE.length + 2), 'Completed successfully'],
      ['cut, no summary', whole.slice(0, whole.indexOf(LOST_TITLE) + LOST_TITLE.length + 2), ''],
      ['double-encoded', JSON.stringify(whole), ''],
      ['nested under card', JSON.stringify({ card }), ''],
      ['questions not an array', JSON.stringify({ questions: { a: card.questions[0] } }), ''],
      ['array of cards', JSON.stringify([card]), ''],
    ]
    for (const [name, preview, summary] of shapes) {
      it(`${name}: the call part sends no title (the reader may read only rec-ok)`, () => {
        const access = recordOptionsReadableBy((id) => id === 'rec-ok')
        const k = wire(formatPreviousConversations(turn({ parts: [askPart(preview, summary)] }) as any, access))
        const d = wire(durable(turn({ parts: [askPart(preview, summary)] })))
        expect(k).to.not.contain(LOST_TITLE)
        expect(d).to.not.contain(LOST_TITLE)
        const view = withReadableCardOptions({ messageType: 'bot_response', parts: [askPart(preview, summary)] }, (id) => id === 'rec-ok')
        expect(wire(view), 'reader view').to.not.contain(LOST_TITLE)
      })
    }
    it('two question calls in one answer: both are checked, not only the one the saved card replaces', () => {
      const access = recordOptionsReadableBy((id) => id === 'rec-ok')
      const first = cardWith([{ id: 'x1', label: 'FIRST-LOST', recordId: LOST }, { id: 'x2', label: 'FIRST-OK', recordId: 'rec-ok' }], 'q-a')
      const msgs = turn({ ...stamped(card), parts: [askPart(JSON.stringify(first), '', 'c1'), askPart(JSON.stringify(card), '', 'c2')] })
      const k = wire(formatPreviousConversations(msgs as any, access))
      expect(k).to.not.contain('FIRST-LOST')
      expect(k).to.not.contain(LOST_TITLE)
      expect(wire(durable(msgs))).to.not.contain('FIRST-LOST')
    })
    it('steered answer: cards in every segment are checked', () => {
      const access = recordOptionsReadableBy((id) => id === 'rec-ok')
      const second = cardWith([{ id: 'y1', label: 'SECOND-LOST', recordId: LOST }], 'q-b')
      const m: any = {
        seq: 3, messageType: 'bot_response', content: 'done',
        parts: [askPart(JSON.stringify(card)), { type: 'user_input', content: 'next', consumed: true },
          askPart(JSON.stringify(second), '', 'c2'), { type: 'user_input', content: 'more', consumed: true },
          { type: 'text', content: 'done', isFinal: true }],
      }
      const k = wire(historyTurns(m, access))
      expect(k).to.not.contain(LOST_TITLE)
      expect(k).to.not.contain('SECOND-LOST')
    })
    it('a regenerated turn: trailing question rows and the stamped answer, every copy checked', () => {
      const access = recordOptionsReadableBy((id) => id === 'rec-ok')
      const older = cardWith([{ id: 'z1', label: 'OLDER-LOST', recordId: LOST }], 'q-old')
      const msgs: any[] = [
        { _id: 'm1', messageType: 'user_query', content: 'Find the plan' },
        { _id: 'm2', messageType: 'bot_response', content: 'Which copy?' },
        { _id: 't1', messageType: 'tool_call', ...stamped(older) },
        { _id: 't2', messageType: 'tool_call', ...stamped(card) },
      ]
      const k = wire(formatPreviousConversations(msgs, access))
      expect(k).to.not.contain('OLDER-LOST')
      expect(k).to.not.contain(LOST_TITLE)
    })
    it('a summary that names the record never replaces a card, removed or kept', () => {
      const only = cardWith([{ id: 'o1', label: LOST_TITLE, recordId: LOST }])
      for (const result of [JSON.stringify(only), JSON.stringify(only).slice(0, 40)]) {
        const rows = readableHistoryToolResults(
          [{ tool_name: 'internaltools__ask_user_question', result, result_summary: `Asked: ${LOST_TITLE}?` }],
          NO_RECORD_OPTIONS,
        )
        expect(wire(rows), 'result_summary passes unchecked').to.not.contain(LOST_TITLE)
      }
      const kept = readableHistoryToolResults(
        [{ tool_name: 'internaltools__ask_user_question', result: JSON.stringify(card), result_summary: `Asked: ${KEPT_TITLE}?` }],
        recordOptionsReadableBy(() => true),
      )
      expect(wire(kept)).to.not.contain(KEPT_TITLE)
    })
    it('the call\'s own args never carry a record-option card to the model', () => {
      const access = recordOptionsReadableBy((id) => id === 'rec-ok')
      for (const preview of [undefined, JSON.stringify(card)]) {
        const k = wire(formatPreviousConversations(turn({ parts: [askPart(preview, 'Completed successfully', 'c1', JSON.stringify(card))] }) as any, access))
        expect(k, 'args carry the card').to.not.contain(LOST_TITLE)
        expect(k).to.not.contain(KEPT_TITLE)
      }
    })
  })

  describe('question-level text', () => {
    it('a header, description or question text on a record question never survives, even when an option is kept', () => {
      const c = cardWith(
        [{ id: 'o1', label: LOST_TITLE, recordId: LOST, description: `About ${LOST_TITLE}` }, { id: 'o2', label: KEPT_TITLE, recordId: 'rec-ok' }],
        'q-1',
        { header: `About ${LOST_TITLE}`, question: `Which copy of ${LOST_TITLE}?`, note: LOST_TITLE },
      )
      const w = wire(formatPreviousConversations(turn(stamped(c)) as any, recordOptionsReadableBy((id) => id === 'rec-ok')))
      expect(w, 'question-level text is not checked').to.not.contain(LOST_TITLE)
      expect(w).to.contain('Several documents match. Which one should I use?')
      const view = withReadableCardOptions({ messageType: 'bot_response', ...stamped(c) }, () => true)
      expect(wire(view), 'reader view').to.not.contain(LOST_TITLE)
    })
  })

  describe('the reader view', () => {
    it('a card held only in a part is filtered and neutral there too', () => {
      const view = withReadableCardOptions(
        { messageType: 'bot_response', parts: [askPart(JSON.stringify(card), `Asked about ${LOST_TITLE}`, 'c1', JSON.stringify(card))] },
        (id) => id === 'rec-ok',
      )
      const w = wire(view)
      expect(w).to.not.contain(LOST_TITLE)
      expect(w).to.not.contain(KEPT_TITLE)
      expect(w).to.not.contain(LOST)
      expect(w).to.contain('rec-ok')
    })
  })
})
