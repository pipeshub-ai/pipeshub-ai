import 'reflect-metadata'
import { expect } from 'chai'
import {
  addMessageStreamParamsSchema,
  agentStreamCreateSchema,
  enterpriseSearchCreateSchema,
  enterpriseSearchStreamCreateSchema,
  regenerateAgentAnswersParamsSchema,
  regenerateAnswersParamsSchema,
} from '../../../../src/modules/enterprise_search/validators/es_validators'
import { checkTurnDates, turnDateMs } from '../../../../src/libs/validators/turn-dates'
import { buildAiChatRequest } from '../../../../src/modules/enterprise_search/utils/ai-chat-payload'
import { storedScopeOf } from '../../../../src/modules/enterprise_search/utils/stored-scope'
import { appliedScopeOf } from '../../../../src/modules/enterprise_search/utils/stored-scope'
import { appliedFiltersFor } from '../../../../src/libs/utils/applied-filters'
import { childInput } from '../../../../src/modules/agent-harness/application/child-run-service'
import { carriesTurnFilters, TURN_FILTERS_FEATURE } from '../../../../src/modules/agent-harness/domain/turn-filters'
import { admissionRequirements } from '../../../../src/modules/agent-harness/domain/worker-compat'
import { chatTurnInput } from '../../../../src/modules/agent-harness/transport/chat-turn-route'
import { admissionBodySchema } from '../../../../src/modules/agent-harness/transport/schemas'
import type { HarnessRun } from '../../../../src/modules/agent-harness/domain/execution'
import { goldenSpecSubject } from '../../agent-harness/support/golden-run-spec'

const CONVERSATION_ID = '507f1f77bcf86cd799439011'
const MESSAGE_ID = '507f1f77bcf86cd799439012'
const DATES = { createdAfter: '2025-01-01', createdBefore: '2025-03-31', modifiedAfter: '2025-02-01T00:00:00Z' }

const ROUTES = [
  { name: 'create', schema: enterpriseSearchCreateSchema, params: undefined },
  { name: 'create (stream)', schema: enterpriseSearchStreamCreateSchema, params: undefined },
  { name: 'follow-up (stream)', schema: addMessageStreamParamsSchema, params: { conversationId: CONVERSATION_ID } },
  { name: 'agent create (stream)', schema: agentStreamCreateSchema, params: { agentKey: 'agent-1' } },
  { name: 'regenerate', schema: regenerateAnswersParamsSchema, params: { conversationId: CONVERSATION_ID, messageId: MESSAGE_ID }, regen: true },
  {
    name: 'agent regenerate',
    schema: regenerateAgentAnswersParamsSchema,
    params: { agentKey: 'agent-1', conversationId: CONVERSATION_ID, messageId: MESSAGE_ID },
    regen: true,
    mode: 'quick',
  },
] as const

const parse = (route: (typeof ROUTES)[number], extra: Record<string, unknown>) =>
  (route.schema as { safeParse: (v: unknown) => { success: boolean; data?: { body: Record<string, unknown> } } }).safeParse({
    params: route.params ?? {},
    body: { ...('regen' in route ? {} : { query: 'q' }), ...('mode' in route ? { chatMode: route.mode } : {}), ...extra },
  })

describe('chat turns take date bounds', () => {
  for (const route of ROUTES) {
    describe(route.name, () => {
      it('keeps the four bounds', () => {
        const parsed = parse(route, { ...DATES, modifiedBefore: '2025-12-31' })
        expect(parsed.success).to.equal(true)
        expect(parsed.data!.body).to.include({ ...DATES, modifiedBefore: '2025-12-31' })
      })

      it('without them the body carries none of the four', () => {
        const parsed = parse(route, {})
        expect(parsed.success).to.equal(true)
        for (const key of ['createdAfter', 'createdBefore', 'modifiedAfter', 'modifiedBefore']) {
          expect(parsed.data!.body).to.not.have.property(key)
        }
      })

      for (const [name, bad] of [
        ['a date that is not a date', { createdAfter: 'yesterday' }],
        ['a datetime without an offset', { modifiedBefore: '2025-01-01T00:00:00' }],
        ['a month that does not exist', { createdBefore: '2025-13-01' }],
        ['an empty bound', { createdAfter: '   ' }],
        ['a bound past 64 characters', { modifiedAfter: '2025-01-01'.padEnd(65, '0') }],
        ['an after-bound in the future (as the AI service refuses it)', { createdAfter: '2099-01-01' }],
        ['a datetime after-bound in the future', { modifiedAfter: '2099-01-01T00:00:00Z' }],
        ['year 0000, which the AI service cannot read', { createdAfter: '0000-01-01T00:00:00Z' }],
        ['createdAfter later than createdBefore', { createdAfter: '2025-03-31', createdBefore: '2025-01-01' }],
        ['modifiedAfter later than modifiedBefore', { modifiedAfter: '2025-03-31', modifiedBefore: '2025-03-30' }],
      ] as const) {
        it(`refuses ${name}`, () => {
          expect(parse(route, bad).success).to.equal(false)
        })
      }

      it('accepts a one-day range', () => {
        expect(parse(route, { createdAfter: '2025-03-31', createdBefore: '2025-03-31' }).success).to.equal(true)
      })
    })
  }
})

describe('turn date bounds: the rules the AI service applies', () => {
  const NOW = Date.UTC(2026, 11, 18, 6, 0, 0)
  const issues = (body: Record<string, string>): string[] => {
    const out: string[] = []
    checkTurnDates(body, { addIssue: (i: { message?: string }) => out.push(String(i.message)) } as never, NOW)
    return out
  }

  it('refuses an after-bound later than now plus five minutes, with the AI service\'s words', () => {
    expect(issues({ createdAfter: '2026-12-19' })).to.deep.equal(['createdAfter cannot be in the future.'])
    expect(issues({ modifiedAfter: '2026-12-18T06:06:00Z' })).to.deep.equal(['modifiedAfter cannot be in the future.'])
  })

  it('keeps a bound inside the grace, today, and any before-bound in the future', () => {
    expect(issues({ modifiedAfter: '2026-12-18T06:04:00Z' })).to.deep.equal([])
    expect(issues({ createdAfter: '2026-12-18' })).to.deep.equal([])
    expect(issues({ createdBefore: '2099-01-01' })).to.deep.equal([])
  })

  it('reads years 0001 to 0099 as those years, not as 19xx', () => {
    expect(turnDateMs('0050-01-01', false)).to.equal(-60589296000000)
    expect(turnDateMs('0001-01-01', false)).to.equal(-62135596800000)
    expect(turnDateMs('0099-12-31', true)).to.equal(-59011459200001)
    expect(issues({ createdAfter: '0050-01-01', createdBefore: '1949-12-31' })).to.deep.equal([])
    expect(issues({ createdAfter: '1949-12-31', createdBefore: '0050-01-01' })).to.have.length(1)
  })

  it('reads a time without seconds, as the AI service does', () => {
    expect(turnDateMs('2025-01-01T12:00Z', false)).to.equal(Date.UTC(2025, 0, 1, 12, 0, 0))
    expect(turnDateMs('2025-01-01T12:00+02:00', false)).to.equal(Date.UTC(2025, 0, 1, 10, 0, 0))
    expect(turnDateMs('2025-01-01T12', false)).to.equal(null)
    expect(turnDateMs('2025-01-01T12:00', false)).to.equal(null)
    expect(issues({ createdBefore: '2025-01-01T12:00Z' })).to.deep.equal([])
  })

  it('a leap day of year 4 is a day, and Feb 30 rolls or clamps as the AI service does', () => {
    expect(turnDateMs('0004-02-29', false)).to.equal(turnDateMs('0004-03-01', false)! - 86400000)
    expect(turnDateMs('2026-02-30', false)).to.equal(turnDateMs('2026-03-01', false))
    expect(turnDateMs('2026-02-30', true)).to.equal(turnDateMs('2026-02-28', true))
  })
})

describe('chat turn dates reach the run', () => {
  it('the durable run input carries them, trimmed, and none when the turn had none', () => {
    const input = chatTurnInput({ query: 'q', chatMode: 'quick', ...DATES, createdAfter: ' 2025-01-01 ' }, 'chat')
    expect(input).to.include(DATES)
    const plain = chatTurnInput({ query: 'q', chatMode: 'quick' }, 'chat')
    expect(plain).to.not.have.any.keys('createdAfter', 'createdBefore', 'modifiedAfter', 'modifiedBefore')
  })

  it('a regenerate carries them too', () => {
    expect(chatTurnInput({ query: '', chatMode: 'quick', ...DATES }, 'chat', 'regenerate')).to.include(DATES)
  })

  it('a turn with bad dates is not a durable turn', () => {
    expect(chatTurnInput({ query: 'q', chatMode: 'quick', createdAfter: 'x' }, 'chat')).to.equal(null)
  })

  it('a dated run requires turn_filters, and a plain one does not', () => {
    const base = goldenSpecSubject().run.input!
    expect(carriesTurnFilters({ ...base, createdBefore: '2025-03-31' })).to.equal(true)
    expect(admissionRequirements({ agentKey: 'a1', input: { ...base, modifiedAfter: '2025-01-01' } }).features).to.include(
      TURN_FILTERS_FEATURE,
    )
    expect(carriesTurnFilters(base)).to.equal(false)
  })

  it("a child run inherits the turn's dates", () => {
    const parent = { ...goldenSpecSubject().run, input: { ...goldenSpecSubject().run.input!, ...DATES } } as HarnessRun
    expect(childInput(parent, 'goal', null)).to.include(DATES)
    expect(childInput(goldenSpecSubject().run as HarnessRun, 'goal', null)).to.not.have.property('createdAfter')
  })

  it('the /runs admission body takes them and refuses a bad or inverted pair', () => {
    expect(admissionBodySchema.safeParse({ query: 'q', idempotencyKey: 'k-1', ...DATES }).success).to.equal(true)
    expect(admissionBodySchema.safeParse({ query: 'q', idempotencyKey: 'k-1', createdAfter: 'x' }).success).to.equal(false)
    expect(
      admissionBodySchema.safeParse({ query: 'q', idempotencyKey: 'k-1', modifiedAfter: '2025-02-01', modifiedBefore: '2025-01-01' })
        .success,
    ).to.equal(false)
  })

  it('the classic loop payload carries them, and none when absent', () => {
    const request = (body: Record<string, unknown>) =>
      buildAiChatRequest({ kind: 'assistant' } as never, { query: 'q', ...body }, { previousConversations: [], conversationId: 'c' } as never)
        .payload as Record<string, unknown>
    expect(request(DATES)).to.include(DATES)
    expect(request({})).to.not.have.property('createdAfter')
  })
})

describe('chat turn dates are stored in appliedFilters', () => {
  it('stores the bounds the turn ran with beside the chips, replacing what the chips said', () => {
    const sent = { apps: [{ id: 'a' }], createdAfter: '2020-01-01' }
    expect(storedScopeOf({ appliedFilters: sent, createdBefore: '2025-03-31' })).to.deep.equal({
      apps: [{ id: 'a' }],
      createdBefore: '2025-03-31',
    })
  })

  it('an API caller with only dates stores them alone', () => {
    expect(storedScopeOf({ createdAfter: '2025-01-01' })).to.deep.equal({ createdAfter: '2025-01-01' })
    expect(appliedScopeOf({ filters: {}, modifiedAfter: '2025-01-01' })).to.deep.equal({
      appliedFilters: { modifiedAfter: '2025-01-01' },
    })
  })

  it('a turn without dates stores what it always did, the same object', () => {
    const sent = { apps: [{ id: 'a' }] }
    expect(storedScopeOf({ appliedFilters: sent })).to.equal(sent)
    expect(storedScopeOf({ filters: {} })).to.equal(undefined)
  })

  it('a viewer other than the asker still sees the dates', () => {
    expect(appliedFiltersFor({ people: [], createdAfter: '2025-01-01' }, 'u1', 'u2')).to.deep.equal({ createdAfter: '2025-01-01' })
  })
})
