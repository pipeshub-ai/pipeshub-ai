import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import {
  readerView,
  resetVisibility,
  type Reader,
  type ReaderRow,
  type ReaderSession,
  type VisibilityDeps,
  unlabelledAnswers,
} from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { VerdictStore } from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/verdict-store'
import { labelContentHash } from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/label'
import { storedCardForm } from '../../../../../../src/libs/utils/card-options-access'
import { AIServiceCommand } from '../../../../../../src/libs/commands/ai_service/ai.service.command'
import { AuthTokenService } from '../../../../../../src/libs/services/authtoken.service'
import { accessCheckBreakers } from '../../../../../../src/modules/enterprise_search/utils/access-check-breaker'

/**
 * With labels on, an answer its label decides skips the per-record view of its text. The options of a card or of a
 * block of answer choices are still each reader's own: an option whose record the reader can no longer open is gone,
 * and someone else's answer carries no block, whatever the label decided about the answer's text.
 */

type Row = ReaderRow & Record<string, unknown>

const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const CHAT = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const DANA = 'd00000000000000000000001'
const CAROL = 'c00000000000000000000002'
const T0 = new Date('2026-10-01T10:00:00Z')
const T1 = new Date('2026-10-02T10:00:00Z')
const appConfig: any = { aiBackend: 'http://ai.invalid', jwtSecret: 'test-jwt', scopedJwtSecret: 'test-scoped' }

const session: ReaderSession = {
  _id: CHAT,
  orgId: ORG,
  userId: DANA,
  sharedWith: [{ userId: CAROL, accessLevel: 'write', addedAt: T0 }],
}

// Who may open which record, read by the per-record check; changed between reads for a revoke.
let opens: Record<string, Set<string>> = {}

const labelled = (row: Row): Row => {
  const labelVer = `${String(row._id).slice(0, 20)}beef`
  row.labelVer = labelVer
  row.provenance = {
    v: 5,
    ver: labelVer,
    contentHash: labelContentHash(String(row.content), (row.parts as unknown[]) ?? []),
    direct: { records: [], vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] },
    parents: [],
    complete: true,
    tagset: 1,
    pub: true,
  }
  return row
}

const card = storedCardForm({
  name: 'ask_user_question',
  questions: [
    {
      uuid: 'q-1',
      question: 'Several documents match. Which one should I use?',
      options: [
        { id: 'o1', label: 'Option 1', recordId: 'rec-a' },
        { id: 'o2', label: 'Option 2', recordId: 'rec-b' },
      ],
    },
  ],
})

// A page whose card and block name no record: nothing on it needs a record check.
let recordFree = false

const plainChoices = {
  id: 'blk-2',
  label: 'Next steps',
  options: [
    { id: 'p1', label: 'Draft the summary' },
    { id: 'p2', label: 'List the owners' },
  ],
}

const recordFreeRows = (): Row[] => [
  { _id: '000000000000000000000001', sessionId: CHAT, seq: 1, orgId: ORG, messageType: 'user_query', authorUserId: DANA, content: 'Find the plan', createdAt: T1 },
  labelled({
    _id: '000000000000000000000002',
    sessionId: CHAT,
    seq: 2,
    orgId: ORG,
    messageType: 'bot_response',
    requestedBy: DANA,
    content: 'Two plans match.',
    parts: [{ type: 'text', content: 'Two plans match.' }],
    answerChoices: plainChoices,
    createdAt: T1,
  }),
]

const rows = (): Row[] => recordFree ? recordFreeRows() : [
  { _id: '000000000000000000000001', sessionId: CHAT, seq: 1, orgId: ORG, messageType: 'user_query', authorUserId: DANA, content: 'Find the plan', createdAt: T1 },
  // The card, on its own row as a turn stores it. Each row has its place in the chat, as a stored row does.
  {
    _id: '000000000000000000000003',
    sessionId: CHAT,
    seq: 2,
    orgId: ORG,
    messageType: 'tool_call',
    requestedBy: DANA,
    content: '',
    tools: [{ toolName: 'ask_user_question', toolResult: card }],
    createdAt: T1,
  },
  labelled({
    _id: '000000000000000000000002',
    sessionId: CHAT,
    seq: 3,
    orgId: ORG,
    messageType: 'bot_response',
    requestedBy: DANA,
    content: 'Two plans match.',
    parts: [{ type: 'text', content: 'Two plans match.' }],
    answerChoices: {
      id: 'blk-1',
      label: 'More like this',
      options: [
        { id: 'c1', recordId: 'rec-a' },
        { id: 'c2', recordId: 'rec-b' },
      ],
    },
    createdAt: T1,
  }),
]

const deps = (): Partial<VisibilityDeps> => ({
  // The label check: the answer used nothing, so its label shows it to every member.
  readable: async (_who, ids) => ({
    readable: new Set(ids),
    asked: new Set(ids),
    deleted: new Set(),
    failed: false,
    validUntil: Date.now() + 30_000,
  }),
  labels: async (_org, ids) =>
    new Map(rows().filter((r) => [...ids].includes(String(r._id))).map((r) => [String(r._id), r as ReaderRow])),
  canUseAgent: async () => false,
  canReadConversation: async () => undefined,
  canReadProject: async () => undefined,
  chats: async () => new Map(),
  isServiceAgent: async () => false,
  sharedText: (text) => text,
  switchAt: async () => T0.getTime(),
  labelRule: async () => true,
  store: new VerdictStore(),
})

const reader = (userId: string): Reader => ({ userId, orgId: ORG })
const viewOf = async (who: string): Promise<{ answer: Row; card: Row }> => {
  const { rows: view, verdicts } = await readerView(reader(who), session, rows(), { member: true, fresh: true, appConfig, deps: deps(), perRecordFor: unlabelledAnswers })
  if (process.env.DBG) console.log(who, JSON.stringify([...verdicts]), JSON.stringify(view))
  const find = (id: string): Row => view.find((r) => r._id === id) as Row
  return { answer: find('000000000000000000000002'), card: find('000000000000000000000003') }
}
const cardOptionIds = (row: Row): string[] =>
  ((row.tools as Array<{ toolResult: unknown }> | undefined) ?? []).flatMap((t) => {
    const result = (typeof t.toolResult === 'string' ? JSON.parse(t.toolResult) : t.toolResult) as {
      questions?: Array<{ options: Array<{ id: string }> }>
    }
    return (result?.questions ?? []).flatMap((q) => q.options.map((o) => o.id))
  })

describe('a label-decided answer: its card and answer choices are each reader\'s own', () => {
  beforeEach(() => {
    opens = {}
    recordFree = false
    accessCheckBreakers.reset()
    sinon.stub(AuthTokenService.prototype, 'generateScopedToken').callsFake((payload: any) => `tok:${payload.userId}`)
    sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
      const viewer = String(this.headers?.Authorization ?? this.headers?.authorization ?? '').replace('Bearer tok:', '')
      const body = typeof this.body === 'string' ? JSON.parse(this.body) : this.body
      const can = opens[viewer] ?? new Set<string>()
      return {
        statusCode: 200,
        data: { accessible: (body.recordIds as string[]).filter((r) => can.has(r)), accessibleUrls: [], unmatchedUrls: [], names: {} },
        msg: '',
      } as any
    })
  })
  afterEach(() => {
    sinon.restore()
    resetVisibility()
    accessCheckBreakers.reset()
  })

  it('the asker, after access to one record was revoked, no longer gets its option in the card or the block', async () => {
    opens[DANA] = new Set(['rec-a', 'rec-b'])
    const before = await viewOf(DANA)
    expect(cardOptionIds(before.card)).to.deep.equal(['o1', 'o2'])
    expect((before.answer.answerChoices as { options: unknown[] }).options).to.have.length(2)

    opens[DANA] = new Set(['rec-b'])
    const after = await viewOf(DANA)
    expect(after.answer.content).to.equal('Two plans match.')
    expect(cardOptionIds(after.card)).to.deep.equal(['o2'])
    expect((after.answer.answerChoices as { options: Array<{ id: string }> }).options.map((o) => o.id)).to.deep.equal(['c2'])
  })

  it('another member shown the answer by its label gets no block of answer choices, and no option they cannot open', async () => {
    opens[CAROL] = new Set(['rec-b'])
    const carols = await viewOf(CAROL)
    expect(carols.answer.content).to.equal('Two plans match.')
    expect(carols.answer).to.not.have.property('answerChoices')
    expect(cardOptionIds(carols.card)).to.not.include('o1')
  })

  it('another member gets no block of answer choices whose options name no record, and the asker keeps it', async () => {
    recordFree = true
    const carols = await viewOf(CAROL)
    expect(carols.answer.content).to.equal('Two plans match.')
    expect(carols.answer).to.not.have.property('answerChoices')
    const danas = await viewOf(DANA)
    expect(danas.answer.answerChoices).to.deep.equal(plainChoices)
  })
})
