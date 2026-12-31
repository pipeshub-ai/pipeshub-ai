import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import {
  historyCardAccess,
  historyForModel,
  newReadable,
  redactMessagesFor,
} from '../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { formatPreviousConversations } from '../../../../src/modules/enterprise_search/utils/utils'
import { asHistory } from '../../../../src/libs/repositories/agent-harness/history-source/mongo'
import { checkedCardAnswers, storedCardReply } from '../../../../src/libs/utils/card-options-access'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'

/**
 * Card options that name records, over random stored layouts (seeded: FUZZ_SEED, FUZZ_N).
 * Each turn may raise a card whose options name records (`recordId`), some readable by the reader and some not,
 * stored the ways the product stores them: a `tool_call` row before a parked answer, the card stamped on the answer,
 * the card only in the answer's question-call part (whole, or cut short), a regenerated answer with trailing card rows,
 * or a steered answer with a card in each segment. The reader's check may also be down. A reply may follow a card,
 * naming an option's title as an old client wrote it, with or without the option ids.
 * Properties:
 *  - no record option's title, description or question text reaches model history on a live route, the durable
 *    import or the owner's own view: titles are never rendered from a stored copy;
 *  - an option of a record the reader cannot read (any record when the check is down) is not in live model history
 *    or the owner's view, and the durable import holds no record option at all.
 * A readable option may be dropped (over-hiding is allowed); none is asserted to stay.
 */
const OWNER = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const ORG = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const appConfig: any = { aiBackend: 'http://localhost:8000', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' }

function rng(seed: number) {
  let a = seed >>> 0
  return () => {
    a |= 0
    a = (a + 0x6d2b79f5) | 0
    let t = Math.imul(a ^ (a >>> 15), 1 | a)
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}
const SEED = Number(process.env.FUZZ_SEED ?? 20261203)
const N = Number(process.env.FUZZ_N ?? 200)

type World = {
  stored: any[]
  raw: any[]
  recordTitles: string[]
  lostIds: string[]
  recordIds: string[]
  readable: string[]
  down: boolean
}

/** A reply as the server stores it: its ids only as far as they check, its text as `storedCardReply` makes it. */
const storedReply = (before: any[], row: any) => {
  const { answers, ...rest } = row
  const kept = checkedCardAnswers(before, answers)
  return { ...rest, content: storedCardReply(before, row.content, kept), ...(kept ? { answers: kept } : {}) }
}

const build = (r: () => number, w: number): World => {
  const pick = <T,>(xs: T[]): T => xs[Math.floor(r() * xs.length)]!
  const raw: any[] = []
  const recordTitles: string[] = []
  const lostIds: string[] = []
  const recordIds: string[] = []
  const readable: string[] = []
  const down = r() < 0.1
  const option = (id: string, k: number) => {
    const kind = pick(['readable', 'lost', 'lost', 'model', 'odd'])
    const title = `T${w}-${id}-${k}-${kind}`
    if (kind === 'model') return { id: `${id}o${k}`, label: title }
    recordTitles.push(title)
    if (kind === 'odd') return { id: `${id}o${k}`, label: title, recordId: pick<unknown>(['', 7, true, { r: 1 }, ['x'], null]) }
    const rec = `rec-${w}-${id}-${k}`
    recordIds.push(rec)
    if (kind === 'readable') readable.push(rec)
    else lostIds.push(rec)
    return { id: `${id}o${k}`, label: title, recordId: rec, ...(r() < 0.3 ? { description: `D-${title}` } : {}) }
  }
  const card = (id: string) => {
    const questions = Array.from({ length: 1 + Math.floor(r() * 2) }, (_, q) => {
      const options = Array.from({ length: 1 + Math.floor(r() * 4) }, (_, k) => option(`${id}q${q}`, k))
      const named = options.find((o: any) => o.recordId !== undefined)
      return {
        uuid: `${id}q${q}`,
        question: named && r() < 0.3 ? `Which copy of Q-${named.label}?` : 'Which one?',
        options,
        ...(named && r() < 0.3 ? { header: `H-${named.label}` } : {}),
      }
    })
    for (const q of questions) {
      if (q.question.startsWith('Which copy of ')) recordTitles.push(q.question)
      if (q.header !== undefined) recordTitles.push(q.header)
    }
    return { name: 'ask_user_question', questions, expiresAt: '2099-01-01T00:00:00Z' }
  }
  const part = (c: unknown, id: string) => {
    const whole = JSON.stringify(c)
    const cut = r() < 0.3
    return {
      type: 'tool_call',
      toolCallId: id,
      toolName: 'internaltools__ask_user_question',
      status: 'completed',
      ...(r() < 0.5 ? { resultSummary: 'Completed successfully' } : {}),
      ...(r() < 0.2 ? { args: whole } : {}),
      resultPreview: cut ? whole.slice(0, Math.max(1, Math.floor(r() * whole.length))) : whole,
    }
  }
  /** A reply naming a picked option by its title, as an old client wrote it. */
  const replyTo = (c: any, id: string) => {
    const q = pick(c.questions as any[])
    const o = pick(q.options as any[])
    return {
      messageType: 'user_query',
      content: `User selections:\n1. "${q.question}" → ${o.label}`,
      ...(r() < 0.7 ? { answers: [{ questionUuid: q.uuid, optionIds: [o.id] }] } : {}),
      _reply: id,
    }
  }
  const turns = 1 + Math.floor(r() * 4)
  for (let i = 0; i < turns; i++) {
    const id = `${w}t${i}`
    raw.push({ messageType: 'user_query', content: `question ${id}` })
    const layout = pick(['plain', 'live', 'stamped', 'parts', 'regen', 'steered'])
    let shown: any
    if (layout === 'plain') raw.push({ messageType: 'bot_response', content: `answer ${id}` })
    else if (layout === 'live') {
      shown = card(id)
      raw.push({ messageType: 'tool_call', content: '', tools: [{ toolName: 'internaltools__ask_user_question', toolResult: shown }] })
      raw.push({ messageType: 'bot_response', content: '', tools: [], parts: [part(card(`${id}p`), `c${id}`)] })
    } else if (layout === 'stamped') {
      shown = card(id)
      raw.push({ messageType: 'bot_response', content: 'Which one?', tools: [{ toolName: 'ask_user_question', toolResult: shown }], parts: r() < 0.5 ? [part(card(`${id}p`), `c${id}`)] : [] })
    } else if (layout === 'parts') {
      shown = card(`${id}b`)
      raw.push({ messageType: 'bot_response', content: '', parts: [part(card(`${id}a`), `a${id}`), part(shown, `b${id}`)] })
    } else if (layout === 'regen') {
      shown = card(`${id}r2`)
      raw.push({ messageType: 'bot_response', content: 'Which one?' })
      raw.push({ messageType: 'tool_call', tools: [{ toolName: 'ask_user_question', toolResult: card(`${id}r1`) }] })
      raw.push({ messageType: 'tool_call', tools: [{ toolName: 'ask_user_question', toolResult: shown }] })
    } else {
      raw.push({
        messageType: 'bot_response',
        content: 'done',
        parts: [part(card(`${id}s1`), `s1${id}`), { type: 'user_input', content: 'next', consumed: true }, part(card(`${id}s2`), `s2${id}`), { type: 'text', content: 'done', isFinal: true }],
      })
    }
    if (r() < 0.6) raw.push(shown !== undefined && r() < 0.7 ? replyTo(shown, id) : { messageType: 'user_query', content: `reply ${id}` })
  }
  // As the server stores them: a reply goes through the store's neutral form, checked against the rows before it.
  const stored = raw.map((row, i) =>
    row._reply === undefined
      ? row
      : storedReply(raw.slice(0, i), row),
  )
  for (const rows of [raw, stored])
    rows.forEach((row, i) => {
      delete row._reply
      Object.assign(row, { _id: `m${w}-${i}`, seq: i, createdAt: new Date(1000 * w + i) })
    })
  return { stored, raw, recordTitles, lostIds, recordIds, readable, down }
}

const leaked = (text: string, needles: string[]) => needles.filter((t) => text.includes(t))

describe('card options that name records never reach a model or a view as a title, over random layouts', function () {
  this.timeout(120000)
  afterEach(() => sinon.restore())
  const r = rng(SEED)
  for (let w = 0; w < N; w++) {
    const world = build(r, w)
    it(`layout ${w} (seed ${SEED})`, async () => {
      sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
        if (!String(this.uri).endsWith('/chat/records/access')) return { statusCode: 200, data: {}, msg: '' } as any
        if (world.down) return { statusCode: 503, data: {}, msg: '' } as any
        const body = typeof this.body === 'string' ? JSON.parse(this.body) : this.body
        const ids: string[] = body?.recordIds ?? []
        return { statusCode: 200, data: { accessible: ids.filter((i) => world.readable.includes(i)), accessibleUrls: [] }, msg: '' } as any
      })
      const unreadable = world.down ? world.recordIds : world.lostIds
      for (const [name, rows] of [['stored', world.stored], ['as an old client wrote them', world.raw]] as const) {
        const memo = newReadable()
        const kept = await historyForModel(appConfig, { userId: OWNER, orgId: ORG }, rows, memo, { agentKey: undefined, ownerId: OWNER })
        const live = JSON.stringify(formatPreviousConversations(kept as any, historyCardAccess(memo)))
        expect(leaked(live, world.recordTitles), `live route model history (${name})`).to.deep.equal([])
        expect(leaked(live, unreadable), `live route model history, unreadable records (${name})`).to.deep.equal([])
      }
      const durable = JSON.stringify(world.stored.map((m) => asHistory(m)))
      expect(leaked(durable, world.recordTitles), 'durable import').to.deep.equal([])
      expect(leaked(durable, world.recordIds), 'durable import, any record').to.deep.equal([])
      const view = JSON.stringify(await redactMessagesFor(appConfig, { userId: OWNER, orgId: ORG }, world.stored, () => OWNER))
      expect(leaked(view, world.recordTitles), "owner's view").to.deep.equal([])
      expect(leaked(view, unreadable), "owner's view, unreadable records").to.deep.equal([])
    })
  }
})
