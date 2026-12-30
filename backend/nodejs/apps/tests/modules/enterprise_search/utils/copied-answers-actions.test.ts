import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { BadRequestError, ConflictError } from '../../../../src/libs/errors/http.errors'
import { refuseRepeatedAction, type ActionJournal } from '../../../../src/modules/agent-harness/application/started-actions'
import type { StoredAnswer } from '../../../../src/modules/agent-harness/domain/started-actions'
import type { Tx } from '../../../../src/libs/repositories/uow'
import { copySessionUpToMessage, createCompareBranch, replaceTurnWithBranch } from '../../../../src/modules/enterprise_search/utils/fork-conversation'
import { configureHeldSources } from '../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { InMemoryChatStore, oid } from '../controller/chat-test-harness'
import { asRequestUser } from '../../../helpers/request-org-context'

/**
 * An answer that ran an action is not generated again, in a copy of its chat either. The copy names no run and holds
 * none of the chat's failed tries, so the copied answer tells it.
 */

const APPROVED = [{ type: 'tool_call', approved: true, toolName: 'send_mail' }]
const event = (type: string, data = {}) => ({ type, data, seq: 1 })
/** The harness's runs: `acted` ran an action, `read` only read, `down` cannot be read. Any other is the chat loop's. */
const journal = {
  hasRun: async (_org: string, runId: string) => ['acted', 'read', 'down'].includes(runId),
  readRun: async (_org: string, runId: string) => {
    if (runId === 'down') throw new Error('the journal is down')
    return [event('run.admitted'), event('tool.intent', { invocationId: 't', toolId: 'jira@default/create_issue', effect: runId === 'acted' ? 'write' : 'read' })]
  },
} as unknown as ActionJournal<Tx>

/** What generating the copied answer again gives, asked as its own chat asks: with no failed try and no run of its own. */
const again = (copy: object) =>
  refuseRepeatedAction(journal, 'org', copy as StoredAnswer).then(
    () => 'goes ahead',
    (e: unknown) => (e instanceof BadRequestError ? 'ran an action' : e instanceof ConflictError ? 'could not be checked' : e),
  )

describe('a copied answer that ran an action is not generated again', () => {
  // No run here is asked what a memory reached, whatever an earlier file of this process wired.
  beforeEach(() => configureHeldSources(undefined))
  afterEach(() => sinon.restore())

  const branchOf = async (answer: Record<string, unknown>, failures: (id: unknown) => object[], runs?: ActionJournal<Tx>) => {
    const store = new InMemoryChatStore()
    store.install()
    const [orgId, owner] = [oid(), oid()]
    const source = store.addSession({ orgId, userId: owner, initiator: owner, title: 'Mail', sessionType: 'chat' })
    store.addMessage(source, { messageType: 'user_query', content: 'Send it' })
    const row = store.addMessage(source, { messageType: 'bot_response', content: 'Sent.', ...answer })
    Object.assign(source, { conversationErrors: failures(row._id) })
    const copy = async (from: typeof source, at: unknown, asked = runs) =>
      asRequestUser({ orgId: String(orgId) }, () =>
        copySessionUpToMessage(from, String(at), String(owner), String(orgId), { sessionType: 'chat' }, undefined, undefined, undefined, undefined, asked),
      )
    const first = await copy(source, row._id)
    const copied = store.messagesOf(first.conversation._id).at(-1)!
    // A copy of the copy: nothing but the copied answer can tell there.
    const second = await copy(store.session(first.conversation._id) as never, copied._id)
    return [copied, store.messagesOf(second.conversation._id).at(-1)!] as object[]
  }

  const failed = (metadata: unknown) => (messageId: unknown) => [{ message: 'It failed.', messageId, metadata }]
  const none = () => []
  const CASES: Array<[what: string, answer: Record<string, unknown>, failures: (id: unknown) => object[], expected: string]> = [
    ['by a failed try', { runId: 'loop' }, failed(new Map([['ranAction', true]])), 'ran an action'],
    ["by its run's journal", { runId: 'acted' }, none, 'ran an action'],
    ['by its own steps', { runId: 'loop', parts: APPROVED }, none, 'ran an action'],
    ['when its journal cannot be read', { runId: 'down' }, none, 'could not be checked'],
    ['not when its run only read', { runId: 'read' }, none, 'goes ahead'],
    ['not after a failed try that did nothing', { runId: 'loop' }, failed(new Map()), 'goes ahead'],
  ]
  for (const [what, answer, failures, expected] of CASES)
    it(`in a branch of the chat, and in a branch of that: ${what}`, async () => {
      for (const copied of await branchOf(answer, failures, journal)) {
        expect(copied).to.not.have.property('runId')
        expect(await again(copied)).to.equal(expected)
      }
    })

  it('in a branch made where no journal can be asked', async () => {
    const [copied] = await branchOf({ runId: 'read' }, none)
    expect(await again(copied!)).to.equal('could not be checked')
  })

  it("in a Compare branch, by a failed try and by another person's steps; and when the branch's answer is chosen", async () => {
    const [ORG, DANA, BOB, SOURCE] = ['1', '2', '3', '4'].map((n) => `6b0c9de2521a64a72eef000${n}`) as [string, string, string, string]
    const rows = [
      { _id: 'a1', messageType: 'bot_response', content: 'Sent.', runId: 'loop' },
      { _id: 'a2', messageType: 'bot_response', content: 'Sent too.', requestedBy: BOB, parts: APPROVED },
      { _id: 'a3', messageType: 'bot_response', content: 'Read.', runId: 'loop' },
      // Only its run's journal tells: what stands for it in the copy may not go ahead either.
      { _id: 'a4', messageType: 'bot_response', content: 'Sent as well.', requestedBy: BOB, runId: 'acted' },
    ].map((fields, i) => ({ dto: { sessionId: SOURCE, orgId: ORG, seq: i + 1, ...fields } }))
    const appended: object[] = []
    const repo = {
      countMessages: async () => rows.length,
      createSession: async (fields: object) => ({ ...fields, _id: '6b0c9de2521a64a72eef9999' }),
      listMessages: async (id: string, q: { skip: number; limit: number }) => (id === 'target' ? [] : rows.slice(q.skip, q.skip + q.limit)),
      appendMessages: async (_id: string, _org: string, batch: object[]) => void appended.push(...batch),
      deleteMessages: async () => undefined,
      discardSession: async () => undefined,
    }
    const chat = { _id: SOURCE, orgId: ORG, userId: DANA, initiator: DANA, title: 't', modelInfo: {}, conversationErrors: failed({ ranAction: true })('a1') }
    await createCompareBranch(chat as never, { _id: 'q', seq: 9 }, DANA, ORG, null, repo as never)
    const inBranch = await Promise.all(appended.map(again))
    expect(inBranch.slice(0, 3)).to.deep.equal(['ran an action', 'ran an action', 'goes ahead'])
    expect(inBranch[3]).to.be.oneOf(['ran an action', 'could not be checked'])
    expect(JSON.stringify(appended[1])).to.not.include('send_mail')
    appended.length = 0
    await replaceTurnWithBranch({ ...chat, _id: 'target', conversationErrors: [] } as never, chat as never, 0, null, repo as never)
    expect(await Promise.all(appended.map(again))).to.deep.equal(['ran an action', 'ran an action', 'goes ahead', 'ran an action'])
  })
})
