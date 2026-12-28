import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { HarnessConversationReader } from '../../../../src/libs/repositories/agent-harness/conversation-reader/mongo'
import { asOfItsOwner } from '../../../../src/libs/repositories/conversation/chat-files'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'
import { getConversationById } from '../../../../src/modules/enterprise_search/controller/es_controller'
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema'
import { ChatSessionMessage } from '../../../../src/modules/enterprise_search/schema/chat.session.message.schema'
import { configureVisibility, resetVisibility } from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { redactRunConversationFor } from '../../../../src/modules/enterprise_search/utils/utils'
import { detachCopiedRuns } from '../../../../src/modules/enterprise_search/utils/copied-runs'
import { stripMessageForCopy } from '../../../../src/modules/enterprise_search/utils/fork-conversation'
import { viewerOf, withoutOthersSteps } from '../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { ProjectService } from '../../../../src/modules/projects/services/project.service'
import { Users } from '../../../../src/modules/user_management/schema/users.schema'
import { behindGuard, realGuards } from '../helpers/guarded-chat'

/**
 * The conversation a run ends with takes a copied answer for whoever asked it, as the page does: the same rows are read
 * both ways from one small store that answers the queries the readers make (order, limit, place, ids, type).
 */

const ASKER = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const SECOND = 'cccccccccccccccccccccccc'
const THIRD = 'eeeeeeeeeeeeeeeeeeeeeeee'
const ORG = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const SESSION = 'dddddddddddddddddddddddd'
const appConfig: any = { aiBackend: 'http://localhost:8000', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' }

const idAt = (n: number): string => n.toString(16).padStart(24, '1')
type Row = Record<string, any>

/** The rows of the chat behind `ChatSessionMessage.find`, for the conditions the readers use. */
const storeOf = (stored: Row[], owner: string, handedOver: Row[]): void => {
  // As the store answers rows of a chat that was handed over; a test without a database can't ask it for the hand-overs.
  const rows = stored.map((row) => asOfItsOwner(row, { ownerId: owner, handedOver }))
  const session = { _id: SESSION, orgId: ORG, userId: owner, initiator: owner, title: 't', isShared: false, sharedWith: [], status: 'complete', isDeleted: false }
  const query = (value: () => unknown): any => {
    const q: any = {}
    for (const m of ['select', 'populate', 'lean', 'session', 'sort', 'skip', 'limit']) q[m] = () => q
    q.exec = async () => value()
    q.then = (ok: (v: unknown) => unknown, bad?: (e: unknown) => unknown) => q.exec().then(ok, bad)
    return q
  }
  sinon.stub(ProjectService, 'getAccessibleProjectIds').resolves([])
  sinon.stub(ProjectService, 'orgHasTeamMembers').resolves(false)
  sinon.stub(Users, 'find').callsFake((() => query(() => [])) as never)
  sinon.stub(ChatSession, 'findOne').callsFake((() => query(() => Object.defineProperty({ ...session }, 'toObject', { value: () => ({ ...session }) }))) as never)
  sinon.stub(ChatSession, 'find').callsFake((() => query(() => [])) as never)
  const matching = (filter: Row = {}): Row[] =>
    rows.filter((row) => {
      const { seq, _id, messageType } = filter
      if (_id?.$in !== undefined && !_id.$in.map(String).includes(row._id)) return false
      if (typeof seq === 'object' && seq !== null) {
        if (seq.$gt !== undefined && !(row.seq > seq.$gt)) return false
        if (seq.$gte !== undefined && !(row.seq >= seq.$gte)) return false
        if (seq.$lt !== undefined && !(row.seq < seq.$lt)) return false
        if (seq.$lte !== undefined && !(row.seq <= seq.$lte)) return false
      }
      return messageType?.$in === undefined || messageType.$in.includes(row.messageType)
    })
  sinon.stub(ChatSessionMessage, 'countDocuments').callsFake((async (filter: Row) => matching(filter).length) as never)
  sinon.stub(ChatSessionMessage, 'find').callsFake(((filter: Row) => {
    let [order, skip, limit] = [1, 0, Number.MAX_SAFE_INTEGER]
    const q = query(() =>
      matching(filter)
        .sort((a, b) => order * (a.seq - b.seq))
        .slice(skip, skip + limit)
        .map((row) => structuredClone(row)),
    )
    q.sort = (by: Row) => ((order = by?.seq ?? 1), q)
    q.skip = (n: number) => ((skip = n), q)
    q.limit = (n: number) => ((limit = n), q)
    return q
  }) as never)
}

const readable = (ids: string[]): void => {
  sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
    return { statusCode: 200, data: this.uri.endsWith('/chat/records/access') ? { accessible: ids, accessibleUrls: [], unmatchedUrls: [], deleted: [] } : {}, msg: '' } as any
  })
}

const pageOf = async (reader: string): Promise<Row[]> => {
  const res: any = { status: () => res, json: sinon.stub() }
  const next = sinon.stub()
  const req: any = {
    headers: { authorization: 'Bearer t' }, body: {}, query: { limit: '100' }, params: { conversationId: SESSION },
    user: { userId: reader, orgId: ORG }, context: { requestId: 'r' }, on: sinon.stub(),
  }
  await (behindGuard(realGuards(), 'read', getConversationById(appConfig) as never, 'chat') as any)(req, res, next)
  sinon.assert.notCalled(next)
  return res.json.firstCall.args[0].conversation.messages
}

/** The frame a run's stream closes with, for the chat's owner, whose own `run` it is. */
const runFrameOf = async (reader: string, run: string): Promise<Row[]> => {
  const finished = await new HarnessConversationReader().finishedConversation({ orgId: ORG, sessionId: SESSION, actorId: reader } as never)
  const shown = await redactRunConversationFor(appConfig, viewerOf(reader, ORG), finished as Row, {
    ownAnswer: run,
    citationsDecided: false,
    checkFailed: false,
  })
  return shown.messages as Row[]
}

/** What a row says to its reader, compared between the two. */
const said = (row: Row | undefined): Row => {
  const { messageType, content, parts = [], tools = [], reasoning = [], answerHidden, activityWithheld, reasonWithheld } = JSON.parse(JSON.stringify(row ?? {}))
  return { messageType, content, parts, tools, reasoning, hidden: answerHidden?.reason, activityWithheld, reasonWithheld }
}

const doc = (n: number, recordId: string, content: string): Row => ({ _id: idAt(0xf00 + n), content, chunkIndex: 1, metadata: { recordId, recordName: `${recordId}.pdf`, connector: 'BOX', webUrl: `https://x/${recordId}`, orgId: ORG } })

/** A copied question and its answer, the newest turn of the chat. `named`: the rows say who asked. */
const copiedTurn = (named: boolean): Row[] => {
  const answer: Row = {
    messageType: 'bot_response', content: 'ANSWERTEXT [1]', runId: 'run-first', ...(named && { requestedBy: ASKER }),
    tools: [{ toolName: 'retrieval__search_internal_knowledge', toolResult: 'rows' }],
    parts: [
      { type: 'tool_call', toolCallId: 'c1', toolName: 'retrieval__search_internal_knowledge', status: 'completed', resultPreview: 'rows' },
      { type: 'text', content: 'ANSWERTEXT [1]', isFinal: true },
    ],
    citations: [{ citationId: doc(1, 'rec-open', 'open excerpt') }],
    sourcesRead: { recordIds: ['rec-open', 'rec-other'], complete: true, callsCounted: true, memories: false },
    sourcesGiven: { recordIds: [], complete: true },
  }
  const copy = detachCopiedRuns(stripMessageForCopy(withoutOthersSteps({ ...answer }, 'bot_response', answer)) as never) as Row
  return [{ messageType: 'user_query', content: 'first question', copied: true, ...(named && { authorUserId: ASKER }) }, copy].map((row, i) => ({
    _id: idAt(i + 1), sessionId: SESSION, orgId: ORG, seq: i + 1, createdAt: new Date(1_700_000_000_000 + i), updatedAt: new Date(1_700_000_000_000 + i),
    ...row, ...(named && { metadata: { partAuthorId: ASKER } }),
  }))
}

describe('the conversation a run ends with takes a copied answer for whoever asked it, as the page does', () => {
  beforeEach(() => configureVisibility({ switchAt: async () => undefined, labelRule: async () => false }))
  afterEach(() => {
    sinon.restore()
    resetVisibility()
  })

  const chats: Array<[string, string, Row[]]> = [
    ["its asker's own chat", ASKER, []],
    ['a chat handed over', SECOND, [{ from: ASKER, seq: 2 }]],
    ['a chat handed over twice', THIRD, [{ from: ASKER, seq: 2 }, { from: SECOND, seq: 2 }]],
    ['a chat handed back to its asker', ASKER, [{ from: ASKER, seq: 2 }, { from: SECOND, seq: 2 }]],
  ]
  for (const [name, owner, handedOver] of chats) {
    for (const [named, open] of [[true, true], [true, false], [false, true], [false, false]] as const) {
      it(`${name}, whose rows ${named ? 'say who asked' : 'name nobody'}, ${open ? 'every source' : 'not every source'} readable`, async () => {
        readable(open ? ['rec-open', 'rec-other'] : ['rec-open'])
        storeOf(copiedTurn(named), owner, handedOver)
        const page = await pageOf(owner)
        const frame = await runFrameOf(owner, 'run-next')
        expect(frame.map(said)).to.deep.equal(page.map(said))
        expect(JSON.stringify(frame).includes('ANSWERTEXT')).to.equal(open || owner === ASKER)
      })
    }
  }
})
