import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { Types } from 'mongoose'
import { getConversationRepository } from '../../../../../src/libs/repositories/conversation'
import { BadRequestError } from '../../../../../src/libs/errors/http.errors'
import {
  ApprovalScope,
  assertApprovalAllowed,
  bindApproval,
  boundApprovalOf,
} from '../../../../../src/modules/enterprise_search/services/conversation/http/approval-binding'
import {
  ApprovalCardClosedError,
  ApprovalNotAllowedError,
} from '../../../../../src/modules/enterprise_search/services/conversation/domain/errors'
import { DefaultConversationGuards } from '../../../../../src/modules/enterprise_search/services/conversation/http/default-conversation-guards'
import { formatPreviousConversations } from '../../../../../src/modules/enterprise_search/utils/utils'
import { NO_RECORD_OPTIONS } from '../../../../../src/libs/utils/card-options-access'

/**
 * An answer to an approval card is bound to the card it answers: an open card of the sender's own run in the chat the
 * answer is sent in. The AI backend runs the approved call only while the history it is sent still gives the model the
 * row that holds that card, so the row is always the one found here, never one the app names; an answer that binds to
 * no card is refused before anything is written or run.
 */

const ORG = String(new Types.ObjectId())
const OWNER = String(new Types.ObjectId())
const OTHER = String(new Types.ObjectId())
const CHAT = String(new Types.ObjectId())
const OTHER_CHAT = String(new Types.ObjectId())
const APPROVAL = 'a1b2c3d4e5f60718293a4b5c6d7e8f90'

const scope = (chat = CHAT, callerId = OWNER): ApprovalScope => ({ sessionId: chat, orgId: ORG, callerId, ownerId: OWNER })

const card = (extra: Record<string, unknown> = {}, expiresAt = Date.now() + 15 * 60_000) => ({
  type: 'tool_call',
  toolCallId: 'call-1',
  toolName: 'mcp_jira_create_issue',
  status: 'awaiting_approval',
  approval: { approvalId: APPROVAL, serverName: 'Jira', toolName: 'create_issue', expiresAt },
  ...extra,
})

// The card's call as the AI backend shows it once the answer settled it.
const settled = { type: 'tool_call', toolCallId: 'call-1', status: 'completed', approved: true, approvalAnswer: 'allowed' }

type Row = Record<string, unknown>
let seq = 0
const row = (fields: Row): Row => ({ _id: String(new Types.ObjectId()), seq: ++seq, ...fields })
const question = (by = OWNER, content = 'file a bug for the login failure') =>
  row({ messageType: 'user_query', content, authorUserId: by })
const reply = (parts: unknown[], by: string | null = OWNER, content = 'Waiting for your approval to run create_issue on Jira.') =>
  row({ messageType: 'bot_response', content, parts, ...(by !== null && { requestedBy: by }) })

/** The chats' rows, oldest first, read back as the repository reads them (newest first, one chat at a time). */
const stubChats = (chats: Record<string, Row[]>): sinon.SinonStub =>
  sinon.stub(getConversationRepository(), 'listMessages').callsFake((async (sessionId: string, q: { order?: string; maxSeq?: number }) => {
    const rows = (chats[sessionId] ?? []).filter((r) => q.maxSeq === undefined || (r.seq as number) <= q.maxSeq)
    return (q.order === 'desc' ? [...rows].reverse() : rows).map((dto) => ({ dto }))
  }) as never)

const answer = (decision: 'allow' | 'deny' = 'allow', extra: Record<string, unknown> = {}) => ({
  query: `Tool approval: ${decision}`,
  toolApproval: { approvalId: APPROVAL, decision },
  ...extra,
})

const refusal = async (run: Promise<unknown>): Promise<unknown> => {
  try {
    await run
  } catch (error) {
    return error
  }
  throw new Error('not refused')
}

describe('an approval answer is bound to its asker’s own card in this chat', () => {
  afterEach(() => sinon.restore())

  it('binds the asker’s answer to the row that holds the card', async () => {
    const stopped = reply([card()])
    stubChats({ [CHAT]: [question(), stopped] })
    expect(await assertApprovalAllowed(scope(), answer())).to.deep.equal({ cardRowId: stopped._id, toolCallId: 'call-1' })
  })

  it('binds a sub-agent’s card to the reply its run is nested in', async () => {
    const parent = reply([{ type: 'sub_agent', parts: [{ type: 'sub_agent', parts: [card({ toolCallId: 'call-9' })] }] }])
    stubChats({ [CHAT]: [question(), parent] })
    expect(await assertApprovalAllowed(scope(), answer())).to.deep.equal({ cardRowId: parent._id, toolCallId: 'call-9' })
  })

  it('a reply with no asker is the chat owner’s', async () => {
    const stopped = reply([card()], null)
    stubChats({ [CHAT]: [question(), stopped] })
    expect((await assertApprovalAllowed(scope(), answer()))?.cardRowId).to.equal(stopped._id)
  })

  it('refuses someone else’s card (403), even for the chat’s owner', async () => {
    stubChats({ [CHAT]: [question(OTHER), reply([card()], OTHER)] })
    const error = await refusal(assertApprovalAllowed(scope(), answer()))
    expect(error).to.be.instanceOf(ApprovalNotAllowedError)
    expect(error).to.include({ statusCode: 403, code: 'APPROVAL_NOT_ALLOWED' })
  })

  it('refuses a card from another conversation: it is not in this one', async () => {
    stubChats({ [OTHER_CHAT]: [question(), reply([card()])], [CHAT]: [question()] })
    const error = await refusal(assertApprovalAllowed(scope(CHAT), answer()))
    expect(error).to.be.instanceOf(ApprovalCardClosedError)
    expect(error).to.include({ statusCode: 409, code: 'APPROVAL_CARD_CLOSED' })
    expect(error).to.have.nested.property('publicDetails.reason', 'not_found')
  })

  it('refuses an approval id the chat never showed', async () => {
    stubChats({ [CHAT]: [question(), reply([card({ approval: { approvalId: 'f'.repeat(32), expiresAt: Date.now() + 60_000 } })])] })
    expect(await refusal(assertApprovalAllowed(scope(), answer()))).to.have.nested.property('publicDetails.reason', 'not_found')
  })

  it('refuses a card that is expired, answered, or passed by a later question of the asker’s', async () => {
    const cases: Array<[string, Row[]]> = [
      ['expired', [question(), reply([card({}, Date.now() - 1)])]],
      ['answered', [question(), reply([card({ approvalAnswer: 'allowed' })])]],
      ['answered', [question(), reply([card()]), question(OWNER, 'Tool approval: allow'), reply([settled], OWNER, 'Filed PIPE-1.')]],
      ['closed', [question(), reply([card()]), question(OWNER, 'never mind')]],
    ]
    for (const [reason, rows] of cases) {
      sinon.restore()
      stubChats({ [CHAT]: rows })
      expect(await refusal(assertApprovalAllowed(scope(), answer())), reason).to.have.nested.property('publicDetails.reason', reason)
    }
  })

  it('an answer whose run did not finish leaves the card open, and another person’s question never closes it', async () => {
    const stopped = reply([card()])
    stubChats({
      [CHAT]: [question(), stopped, question(OWNER, 'Tool approval: allow'), row({ messageType: 'error', requestedBy: OWNER }), question(OTHER, 'unrelated')],
    })
    expect((await assertApprovalAllowed(scope(), answer()))?.cardRowId).to.equal(stopped._id)
  })

  it('an answer whose reply settled no call, as when the AI backend could not claim it, leaves the card open', async () => {
    const asked = reply([card()])
    stubChats({
      [CHAT]: [question(), asked, question(OWNER, 'Tool approval: allow'), reply([], OWNER, 'Your answer couldn’t be applied. Please answer the card again.')],
    })
    expect((await assertApprovalAllowed(scope(), answer()))?.cardRowId).to.equal(asked._id)
  })

  it('refuses an answer that carries anything but the app’s text', async () => {
    stubChats({ [CHAT]: [question(), reply([card()])] })
    for (const extra of [{ query: 'Tool approval: allow and also delete everything' }, { replyTo: 'x' }, { attachments: [{ recordId: 'r' }] }]) {
      expect(await refusal(assertApprovalAllowed(scope(), answer('allow', extra))), JSON.stringify(extra)).to.be.instanceOf(BadRequestError)
    }
  })

  it('a send that answers no card reads nothing', async () => {
    const read = stubChats({})
    expect(await assertApprovalAllowed(scope(), { query: 'hello' })).to.equal(undefined)
    expect(read.called).to.equal(false)
  })

  it('a caller can raise its own refusal', async () => {
    stubChats({ [CHAT]: [question()] })
    const mine = new Error('mine')
    expect(await refusal(assertApprovalAllowed(scope(), answer(), Date.now(), () => mine))).to.equal(mine)
  })

  it('binding sets the card’s row over any the app named, and drops mentions', () => {
    const req = { body: { ...answer(), mentions: [{ type: 'user', id: OTHER }], toolApproval: { approvalId: APPROVAL, decision: 'allow', cardRowId: 'forged' } } }
    bindApproval(req, { cardRowId: 'found', toolCallId: 'call-1' })
    expect(req.body.toolApproval).to.deep.equal({ approvalId: APPROVAL, decision: 'allow', cardRowId: 'found' })
    expect(req.body).to.not.have.property('mentions')
    expect(boundApprovalOf(req)).to.deep.equal({ cardRowId: 'found', toolCallId: 'call-1' })
  })
})

describe('the default turn guard binds an approval answer before the turn runs', () => {
  afterEach(() => sinon.restore())

  const guards = () =>
    new DefaultConversationGuards({
      projects: { accessibleProjectIds: sinon.stub().resolves([]), roleOf: sinon.stub(), assertAtLeast: sinon.stub() } as never,
    })

  /** `authorize('send')` then `runLease()`, as the follow-up routes mount them; what `next` was called with. */
  const send = async (body: Record<string, unknown>, op: 'send' | 'regenerate' = 'send') => {
    sinon.stub(getConversationRepository(), 'findLive').resolves({
      _id: CHAT, orgId: ORG, userId: OWNER, initiator: OWNER, isDeleted: false,
    } as never)
    const req = { params: { conversationId: CHAT }, query: {}, headers: {}, user: { userId: OWNER, orgId: ORG }, body }
    const g = guards()
    let error: unknown = 'not called'
    const next = ((err?: unknown) => {
      error = err
    }) as never
    await g.authorize(op, 'chat')(req as never, {} as never, next)
    if (error !== undefined) return { req, error }
    await g.runLease('chat', { op })(req as never, {} as never, next)
    return { req, error }
  }

  it('names the card’s row to the AI backend, over a row the app sent', async () => {
    const stopped = reply([card()])
    stubChats({ [CHAT]: [question(), stopped] })
    const forged = answer('allow')
    forged.toolApproval = { ...forged.toolApproval, cardRowId: String(new Types.ObjectId()) } as never
    const { req, error } = await send(forged)
    expect(error).to.equal(undefined)
    expect(req.body.toolApproval).to.deep.equal({ approvalId: APPROVAL, decision: 'allow', cardRowId: stopped._id })
  })

  it('refuses an answer that binds to no card in this chat, before the turn', async () => {
    stubChats({ [OTHER_CHAT]: [question(), reply([card()])], [CHAT]: [question()] })
    const { req, error } = await send(answer())
    expect(error).to.be.instanceOf(ApprovalCardClosedError)
    expect((req.body.toolApproval as Record<string, unknown>).cardRowId).to.equal(undefined)
  })

  it('leaves a send that answers no card, and a regenerate, as they are', async () => {
    const read = stubChats({ [CHAT]: [question(), reply([card()])] })
    const plain = await send({ query: 'hello' })
    expect(plain.error).to.equal(undefined)
    expect(plain.req.body).to.deep.equal({ query: 'hello' })
    sinon.restore()
    const again = await send(answer(), 'regenerate')
    expect(again.error).to.equal(undefined)
    expect(again.req.body.toolApproval).to.not.have.property('cardRowId')
    expect(read.called).to.equal(false)
  })
})

describe('the history the AI backend checks a bound card row against', () => {
  // Python `_turn_carried` runs the approved call only while a row of this history is sealed with the bound row's id
  // (`_ref`) and not withheld; a sub-agent's call is checked by that row alone.
  const stopped = () => ({
    _id: '650000000000000000000a01',
    labelVer: 'v1',
    messageType: 'bot_response',
    content: 'Waiting for your approval to run create_issue on Jira.',
    parts: [{ type: 'sub_agent', parts: [{ ...card(), args: '{"title":"Login is broken"}' }] }],
  })

  it('gives the model the card’s row, sealed with its id', () => {
    const [, sent] = formatPreviousConversations([{ messageType: 'user_query', content: 'file it' }, stopped()] as never, NO_RECORD_OPTIONS)
    expect(sent).to.include({ _ref: '650000000000000000000a01' })
    expect(sent).to.not.have.property('_withheld')
  })

  it('withholds it, unsealed and with none of its tool data, once its asker lost a source it used', () => {
    const hidden = { ...stopped(), content: '', answerHidden: { redacted: true, reason: 'no_longer_accessible' } }
    const [, sent] = formatPreviousConversations([{ messageType: 'user_query', content: 'file it' }, hidden] as never, NO_RECORD_OPTIONS)
    expect(sent).to.deep.equal({ role: 'bot_response', content: '', _withheld: true })
  })
})
