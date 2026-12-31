import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import jwt from 'jsonwebtoken'
import { getConversationById } from '../../../../src/modules/enterprise_search/controller/es_controller'
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema'
import { ChatSessionMessage } from '../../../../src/modules/enterprise_search/schema/chat.session.message.schema'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'
import { ProjectService } from '../../../../src/modules/projects/services/project.service'
import { getConversationRepository } from '../../../../src/libs/repositories/conversation'
import { Users } from '../../../../src/modules/user_management/schema/users.schema'
import { configureHeldSources } from '../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { labelContentHash } from '../../../../src/modules/enterprise_search/services/conversation/privacy/label'
import { configureVisibility, resetVisibility } from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { behindGuard, realGuards } from '../helpers/guarded-chat'

/**
 * A shared chat whose first answer lists the high priority tickets: it cites some, its reply counted more, and its
 * question picked the tracker. Read through the real route in each of the ways an org's answers are judged. The access
 * route and the store are stubbed.
 */

const ORG = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const SESSION = 'dddddddddddddddddddddddd'
const ASKER = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const READER = 'cccccccccccccccccccccccc'
const TRACKER = 'app-tracker'
const TEXT = 'Of 204 high priority tickets, 12 have no due date [1].'
const TICKETS = Array.from({ length: 204 }, (_, i) => `ticket-${String(i).padStart(4, '0')}`)
const CITED = TICKETS.slice(0, 61)
const LISTED = TICKETS.slice(0, 74)
const COUNTED = TICKETS.slice(74)
const ALL = [...TICKETS, TRACKER]

const appConfig: any = { aiBackend: 'http://localhost:8000', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' }

const chain = (value: unknown): any => {
  const q: any = {}
  for (const m of ['select', 'sort', 'skip', 'limit', 'populate', 'lean', 'session']) q[m] = sinon.stub().returns(q)
  q.exec = sinon.stub().resolves(value)
  q.then = (ok: (v: unknown) => unknown, bad?: (e: unknown) => unknown) => Promise.resolve(value).then(ok, bad)
  return q
}

const QUESTION = {
  _id: '000000000000000000000001', seq: 1, sessionId: SESSION, orgId: ORG, messageType: 'user_query', content: 'Which tickets are high priority?',
  createdAt: new Date(900), authorUserId: ASKER, appliedFilters: { apps: [{ id: TRACKER, name: 'Tracker', mentioned: false }], kb: [] },
}
const PARTS = [
  { type: 'tool_call', toolCallId: 't1', toolName: 'knowledgegraph__find_records', status: 'completed', args: '{}' },
  { type: 'text', content: TEXT, isFinal: true },
]
/** `whole`: what its lists say since the reply names what its figures rest on; false: as it was stored before. */
const answerRow = (whole: boolean) => ({
  _id: '111111111111111111111111', seq: 2, sessionId: SESSION, orgId: ORG, messageType: 'bot_response', content: TEXT, status: 'complete',
  createdAt: new Date(1000), requestedBy: ASKER, inReplyTo: QUESTION._id, attachments: [], referenceData: [], parts: PARTS,
  citations: CITED.map((recordId, i) => ({
    citationId: { _id: (0xe00000000000 + i).toString(16).padStart(24, 'e'), content: 'type TICKET', chunkIndex: i + 1, metadata: { recordId, recordName: 'T', orgId: ORG } },
  })),
  sourcesRead: {
    recordIds: whole ? TICKETS : LISTED, complete: whole, callsCounted: true, memories: false, ...(whole && { tallied: COUNTED }),
  },
  sourcesGiven: { recordIds: [], complete: true, memories: false },
  labelVer: 'l1',
  provenance: {
    v: 5, ver: 'l1', contentHash: labelContentHash(TEXT, PARTS as never), parents: [], complete: whole, tagset: 1, pub: false,
    ...(!whole && { incomplete: ['untagged_prompt_part:unnamed'] }),
    direct: { records: TICKETS, vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] },
  },
})

/** How an org's answers are judged: by their labels, by their labels and for others by each record, and without labels. */
const WAYS = {
  'by labels': { labelRule: true, strictLabels: true },
  'by labels and each record': { labelRule: true, strictLabels: false },
  'without labels': { labelRule: false, strictLabels: true },
} as const

describe('who sees an answer that counted records', () => {
  let opens: Record<string, string[]>

  beforeEach(() => {
    opens = { [ASKER]: ALL, [READER]: ALL }
    configureHeldSources(undefined, async () => false)
    sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
      if (!String(this.uri).endsWith('/chat/records/access')) return { statusCode: 200, data: {}, msg: '' } as any
      const token = String(this.headers?.authorization ?? '').replace(/^Bearer /, '')
      const userId = (jwt.decode(token) as { userId?: string } | null)?.userId ?? ''
      const { recordIds = [] } = typeof this.body === 'string' ? JSON.parse(this.body) : (this.body ?? {})
      return { statusCode: 200, data: { accessible: recordIds.filter((id: string) => opens[userId]?.includes(id)), accessibleUrls: [], unmatchedUrls: [] }, msg: '' } as any
    })
    sinon.stub(ProjectService, 'getAccessibleProjectIds').resolves([])
    sinon.stub(ProjectService, 'orgHasTeamMembers').resolves(false)
    sinon.stub(Users, 'find').returns(chain([]))
    sinon.stub(ChatSession, 'find').returns(chain([]))
    sinon.stub(ChatSession, 'findOne').returns(
      chain({ _id: SESSION, orgId: ORG, userId: ASKER, initiator: ASKER, title: 't', isShared: true, sharedWith: [{ userId: READER, accessLevel: 'read' }], status: 'complete' }),
    )
  })
  afterEach(() => {
    sinon.restore()
    resetVisibility()
    configureHeldSources(undefined)
  })

  /** The answer as `userId` reads it: its text, or why it is hidden. */
  const seen = async (userId: string, whole: boolean, way: keyof typeof WAYS): Promise<string> => {
    const { labelRule, strictLabels } = WAYS[way]
    configureVisibility({ switchAt: async () => undefined, labelRule: async () => labelRule, strictLabels: async () => strictLabels } as never)
    const row = answerRow(whole)
    const messages = [QUESTION, row]
    ;(ChatSessionMessage.countDocuments as sinon.SinonStub).restore?.()
    ;(ChatSessionMessage.find as sinon.SinonStub).restore?.()
    ;(getConversationRepository().listMessageLabels as sinon.SinonStub).restore?.()
    sinon.stub(ChatSessionMessage, 'countDocuments').resolves(messages.length)
    sinon.stub(ChatSessionMessage, 'find').returns(chain(messages))
    sinon.stub(getConversationRepository(), 'listMessageLabels').callsFake(async () => new Map([[row._id, row]]) as never)
    const res: any = { status: sinon.stub().returnsThis(), json: sinon.stub() }
    const next = sinon.stub()
    const read = behindGuard(realGuards(), 'read', getConversationById(appConfig) as never, 'chat') as any
    await read({
      headers: { authorization: 'Bearer t' }, body: {}, query: {}, params: { conversationId: SESSION },
      user: { userId, orgId: ORG }, context: { requestId: 'r' }, on: sinon.stub(),
    }, res, next)
    sinon.assert.notCalled(next)
    const shown = res.json.firstCall.args[0].conversation.messages.find((m: any) => m.messageType !== 'user_query')
    return shown.answerHidden?.reason ?? shown.content
  }

  for (const way of Object.keys(WAYS) as Array<keyof typeof WAYS>)
    describe(`judged ${way}`, () => {
      it('shows to a reader who can open every record it rests on, listed or only counted, and hides again once one closes', async () => {
        expect(await seen(READER, true, way)).to.equal(TEXT)
        for (const closed of [COUNTED.at(-1), LISTED.at(-1), CITED[0]]) {
          opens[READER] = ALL.filter((id) => id !== closed)
          expect(await seen(READER, true, way), closed).to.not.equal(TEXT)
        }
        opens[READER] = ALL
        expect(await seen(READER, true, way)).to.equal(TEXT)
      })

      it('stays with the person who asked while a record it only counted is closed to them', async () => {
        opens[ASKER] = ALL.filter((id) => !COUNTED.includes(id))
        expect(await seen(ASKER, true, way)).to.equal(TEXT)
      })

      it('one stored before stays hidden from others, and never as something they lost', async () => {
        expect(await seen(READER, false, way)).to.equal(way === 'by labels' ? 'personal' : 'sources_not_known')
        expect(await seen(ASKER, false, way)).to.equal(TEXT)
      })
    })
})
