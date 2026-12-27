import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { historyForModel, newReadable, redactMessagesFor } from '../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { storedCardForm } from '../../../../src/libs/utils/card-options-access'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'
import { AuthTokenService } from '../../../../src/libs/services/authtoken.service'

/**
 * A card of records is stored with neutral option names. A reader sees a record's name only when the access check of
 * that render finds the record readable for them and gives its name; anything else shows the neutral name. A name is
 * rendered into the reader's copy only: never into what is stored, and never into model history.
 */
const appConfig: any = { aiBackend: 'http://localhost:8000', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' }
const OWNER = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const ORG = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const NAME_A = 'Plan for the north site'
const NAME_B = 'Plan for the south site'

const card = storedCardForm({
  name: 'ask_user_question',
  questions: [{ uuid: 'q-1', question: 'Several documents match. Which one should I use?', options: [
    { id: 'o1', label: 'Option 1', recordId: 'rec-a' },
    { id: 'o2', label: 'Option 2', recordId: 'rec-b' },
  ] }],
})
const conversation = (): any[] => [
  { _id: 'm1', messageType: 'user_query', content: 'Find the plan', senderId: OWNER },
  { _id: 'm2', messageType: 'tool_call', content: '', senderId: OWNER, tools: [{ toolName: 'ask_user_question', toolResult: card }] },
]

type Answer = { status?: number; accessible?: string[]; names?: unknown }
const stubCheck = (answer: Answer) => {
  sinon.stub(AuthTokenService.prototype, 'generateScopedToken').returns('tok')
  return sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
    if (answer.status !== undefined) return { statusCode: answer.status, data: {}, msg: '' } as any
    return { statusCode: 200, data: { accessible: answer.accessible ?? [], accessibleUrls: [], ...('names' in answer ? { names: answer.names } : {}) }, msg: '' } as any
  })
}
const bodyOf = (call: sinon.SinonSpyCall): any => {
  const body = (call.thisValue as any).body
  return typeof body === 'string' ? JSON.parse(body) : body
}
const render = (messages: any[]) => redactMessagesFor(appConfig, { userId: OWNER, orgId: ORG }, messages, () => OWNER)
const labels = (messages: any[]): string[] => {
  const tool = messages.find((m) => m.messageType === 'tool_call')?.tools?.[0]
  const result = typeof tool?.toolResult === 'string' ? JSON.parse(tool.toolResult) : tool?.toolResult
  return (result?.questions?.[0]?.options ?? []).map((o: any) => o.label)
}

describe('names of the records a card offers, rendered per reader', () => {
  afterEach(() => sinon.restore())

  it('a reader sees the names the check gives for the records they can read now, from one access call', async () => {
    const check = stubCheck({ accessible: ['rec-a', 'rec-b'], names: { 'rec-a': NAME_A, 'rec-b': NAME_B } })
    const view = await render(conversation())
    expect(labels(view)).to.deep.equal([NAME_A, NAME_B])
    expect(check.callCount).to.equal(1)
    expect(bodyOf(check.firstCall).recordIds).to.have.members(['rec-a', 'rec-b'])
  })

  it('a second reader who lost a record never sees its name, and a readable record with no name shows "Option N"', async () => {
    stubCheck({ accessible: ['rec-b'], names: {} })
    const view = await render(conversation())
    expect(JSON.stringify(view)).to.not.contain(NAME_A)
    expect(labels(view)).to.deep.equal(['Option 2'])
  })

  it('a name the check gives for a record it did not find readable is not shown', async () => {
    stubCheck({ accessible: ['rec-b'], names: { 'rec-a': NAME_A, 'rec-b': NAME_B } })
    const view = await render(conversation())
    expect(JSON.stringify(view)).to.not.contain(NAME_A)
    expect(labels(view)).to.deep.equal([NAME_B])
  })

  it('an access check that cannot answer shows no name', async () => {
    stubCheck({ status: 503 })
    const view = await render(conversation())
    expect(JSON.stringify(view)).to.not.match(/Plan for the/)
  })

  for (const [what, names] of [
    ['no names at all', undefined],
    ['names that are blank', { 'rec-a': '  ', 'rec-b': '' }],
  ] as const) {
    it(`a check that answers ${what} for names shows "Option N" and keeps its access answer`, async () => {
      stubCheck(names === undefined ? { accessible: ['rec-a', 'rec-b'] } : { accessible: ['rec-a', 'rec-b'], names })
      const view = await render(conversation())
      expect(labels(view)).to.deep.equal(['Option 1', 'Option 2'])
    })
  }

  // A malformed names field makes the whole answer malformed: nothing it says is trusted, so no option is shown.
  for (const [what, names] of [
    ['names that are not text', { 'rec-a': 42, 'rec-b': ['x'] }],
    ['a list instead of a map', [NAME_A, NAME_B]],
  ] as const) {
    it(`a check that answers ${what} for names is a failed check: no option of the card is shown`, async () => {
      stubCheck({ accessible: ['rec-a', 'rec-b'], names })
      const view = await render(conversation())
      expect(labels(view)).to.deep.equal([])
      expect(JSON.stringify(view)).to.not.contain(NAME_A)
    })
  }

  it('the stored messages are unchanged after a render that showed names', async () => {
    stubCheck({ accessible: ['rec-a', 'rec-b'], names: { 'rec-a': NAME_A, 'rec-b': NAME_B } })
    const stored = conversation()
    const before = JSON.stringify(stored)
    const view = await render(stored)
    expect(labels(view)).to.deep.equal([NAME_A, NAME_B])
    expect(JSON.stringify(stored)).to.equal(before)
  })

  it('model history is never given names: one access call, and it shows none', async () => {
    const check = stubCheck({ accessible: ['rec-a', 'rec-b'], names: { 'rec-a': NAME_A, 'rec-b': NAME_B } })
    const kept = await historyForModel(appConfig, { userId: OWNER, orgId: ORG }, conversation(), newReadable(), { agentKey: undefined, ownerId: OWNER })
    expect(JSON.stringify(kept)).to.not.match(/Plan for the/)
    expect(check.callCount).to.equal(1)
  })

  it("a later render with the same memo names a card's records only from its own call", async () => {
    const check = stubCheck({ accessible: ['rec-a', 'rec-b'], names: { 'rec-a': NAME_A, 'rec-b': NAME_B } })
    const known = newReadable()
    await redactMessagesFor(appConfig, { userId: OWNER, orgId: ORG }, conversation(), () => OWNER, { known })
    // The memo is this reader's own and holds names only of records it found readable.
    expect([...known.names.keys()].every((id) => known.ids.has(id))).to.equal(true)
    check.resetBehavior()
    check.resolves({ statusCode: 200, data: { accessible: ['rec-b'], accessibleUrls: [], names: { 'rec-a': NAME_A, 'rec-b': NAME_B } }, msg: '' } as any)
    const again = await redactMessagesFor(appConfig, { userId: OWNER, orgId: ORG }, conversation(), () => OWNER, { known })
    expect(labels(again)).to.deep.equal([NAME_B])
    expect(JSON.stringify(again)).to.not.contain(NAME_A)
  })
})
