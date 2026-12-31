import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import {
  getAgentConversationById,
  getConversationById,
} from '../../../../src/modules/enterprise_search/controller/es_controller'
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema'
import { ChatSessionMessage } from '../../../../src/modules/enterprise_search/schema/chat.session.message.schema'
import { labelContentHash } from '../../../../src/modules/enterprise_search/services/conversation/privacy/label'
import { LABEL_SCHEMA_VERSION } from '../../../../src/modules/enterprise_search/services/conversation/privacy/label.types'
import {
  configureVisibility,
  resetVisibility,
} from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'
import { ProjectService } from '../../../../src/modules/projects/services/project.service'
import { Users } from '../../../../src/modules/user_management/schema/users.schema'
import { behindGuard, realGuards } from '../helpers/guarded-chat'

/**
 * A long chat opens a page at a time. The page is counted, read, and judged with the rows around it in reads of their
 * own, and others write in between: an answer is still judged with its own question, and no message is lost or doubled.
 */

const OWNER = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const READER = 'cccccccccccccccccccccccc'
const ORG = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const SESSION = 'dddddddddddddddddddddddd'
const CLOSED = 'closed-file'
const SECRET = 'the-plan-says-nine-million'

const appConfig: any = { aiBackend: 'http://localhost:8000', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' }

type Row = Record<string, any>
const question = (content: string, rest: Row = {}): Row => ({ messageType: 'user_query', content, ...rest })
const answer = (content: string, rest: Row = {}): Row => ({ messageType: 'bot_response', content, citations: [], ...rest })
/** `n` turns nobody hides. */
const talk = (n: number): Row[] => Array.from({ length: n }, (_, i) => [question(`question ${i}`), answer(`answer ${i}`)]).flat()

/** A question with a file nobody here can open any more, the card the assistant asked on, and the answer from the file. */
const aboutTheFile = (): Row[] => [
  question('What does the attached plan say?', { attachments: [{ recordId: CLOSED, recordName: 'plan.pdf' }] }),
  { messageType: 'tool_call', content: SECRET, tools: [{ toolName: 'ask_user_question', toolResult: { questions: [{ question: SECRET }] } }] },
  answer(SECRET, { status: 'stopped' }),
]
/** What two others write, one row after the other: a question nobody hides, its answer, and so on. */
const others = (n: number): Row[] => talk(3).slice(0, n)

const asStored = (rows: Row[], from = 0): Row[] =>
  rows.map((m, i) => ({
    _id: (0x1000 + from + i).toString(16).padStart(24, '0'),
    sessionId: SESSION,
    orgId: ORG,
    seq: from + i + 1,
    createdAt: new Date(1_000 + from + i),
    ...(m.messageType === 'user_query' ? { authorUserId: OWNER } : { requestedBy: OWNER }),
    ...m,
  }))

const chain = (value: () => unknown): any => {
  const q: any = {}
  for (const m of ['select', 'sort', 'skip', 'limit', 'populate', 'lean', 'session']) q[m] = () => q
  q.exec = async () => value()
  q.then = (ok: (v: unknown) => unknown, bad?: (e: unknown) => unknown) => Promise.resolve(value()).then(ok, bad)
  return q
}

/** When the others' rows land: once the chat's rows are counted, or once the page itself is read. */
type Moment = 'after the count' | 'after the page is read'

/** The chat's rows in a store others write to: `meanwhile` happens at `moment` of the next page read, once. */
class Chat {
  readonly rows: Row[]
  private landing: { moment: Moment; write: () => void } | undefined

  constructor(rows: Row[]) {
    this.rows = asStored(rows)
  }

  write(rows: Row[]): void {
    this.rows.push(...asStored(rows, this.rows.length))
  }

  meanwhile(moment: Moment, write: () => void): void {
    this.landing = { moment, write }
  }

  private land(moment: Moment): void {
    if (this.landing?.moment !== moment) return
    const { write } = this.landing
    this.landing = undefined
    write()
  }

  private at(filter: any): Row[] {
    const { $gt = -Infinity, $gte = -Infinity, $lt = Infinity, $lte = Infinity } = filter?.seq ?? {}
    const ids: string[] | undefined = filter?._id?.$in?.map(String)
    return this.rows.filter(
      (m) => m.seq > $gt && m.seq >= $gte && m.seq < $lt && m.seq <= $lte && (!ids || ids.includes(m._id)),
    )
  }

  stub(): void {
    ;(ChatSessionMessage.countDocuments as unknown as sinon.SinonStub).callsFake(async (filter: any) => {
      const n = this.at(filter).length
      this.land('after the count')
      return n
    })
    ;(ChatSessionMessage.find as sinon.SinonStub).callsFake((filter: any) => {
      let order = 1
      let skip = 0
      let limit = Infinity
      const q = chain(() => {
        const rows = this.at(filter)
        const page = (order === -1 ? rows.reverse() : rows).slice(skip, skip + limit).map((m) => ({ ...m }))
        if (limit !== Infinity) this.land('after the page is read')
        return page
      })
      q.sort = (by: { seq?: number }) => ((order = by.seq ?? 1), q)
      q.skip = (n: number) => ((skip = n), q)
      q.limit = (n: number) => ((limit = n), q)
      return q
    })
  }
}

type Handler = (req: never, res: never, next: never) => Promise<unknown>
const ROUTES = {
  'a chat': { kind: {}, handler: () => behindGuard(realGuards(), 'read', getConversationById(appConfig) as Handler, 'chat') },
  'a chat with an agent': {
    kind: { agentKey: 'agent-1' },
    handler: () => behindGuard(realGuards(), 'read', getAgentConversationById(appConfig) as Handler, 'agent'),
  },
} as const
type Route = keyof typeof ROUTES

/** What `userId`'s page shows of the chat: its messages, and whether there are older ones. */
const open = async (route: Route, userId: string, page: number, limit: number): Promise<{ messages: Row[]; older: boolean }> => {
  const json = sinon.stub()
  const next = sinon.stub()
  const res = { status: () => ({ json }), json }
  const req = {
    headers: { authorization: 'Bearer t' },
    body: {},
    params: { conversationId: SESSION, agentKey: 'agent-1' },
    query: { page: String(page), limit: String(limit) },
    user: { userId, orgId: ORG },
    context: { requestId: 'r' },
    on: () => undefined,
  }
  await ROUTES[route].handler()(req as never, res as never, next as never)
  if (next.called) throw next.firstCall.args[0]
  const { conversation } = json.firstCall.args[0]
  return { messages: conversation.messages, older: conversation.pagination.hasNextPage }
}

/** Where the turn about the file stands: at the end of the chat, in its middle, near its beginning. */
const PLACES = [
  { turnsBefore: 40, rowsAfter: 2, limit: 3 },
  { turnsBefore: 40, rowsAfter: 44, limit: 15 },
  { turnsBefore: 5, rowsAfter: 98, limit: 11 },
]

// An answer's sources are kept with it only since labels came in: these are the ways an answer without them is judged.
const WITHOUT_LABELS: Array<[string, Row, Row]> = [
  ['answers carry no labels', { switchAt: async () => undefined, labelRule: async () => false }, {}],
  ['only new answers carry labels', { switchAt: async () => undefined, labelRule: async () => true, strictLabels: async () => false }, {}],
  [
    'an answer from before labels',
    { switchAt: async () => 4_000_000_000_000, labelRule: async () => true, strictLabels: async () => true },
    { labelVer: 'legacy' },
  ],
]

describe('a page of a long chat, read while others write', () => {
  const start = (route: Route): void => {
    sinon.stub(ProjectService, 'getAccessibleProjectIds').resolves([])
    sinon.stub(ProjectService, 'orgHasTeamMembers').resolves(false)
    sinon.stub(Users, 'find').returns(chain(() => []))
    const session = {
      _id: SESSION, orgId: ORG, userId: OWNER, initiator: OWNER, ...ROUTES[route].kind,
      title: 't', isShared: true, sharedWith: [{ userId: READER }], status: 'complete',
    }
    sinon.stub(ChatSession, 'findOne').returns(chain(() => session))
    sinon.stub(ChatSession, 'find').returns(chain(() => []))
    sinon.stub(ChatSessionMessage, 'countDocuments')
    sinon.stub(ChatSessionMessage, 'find')
    // Nobody can open the plan any more; everything else is open to everyone.
    sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
      const asked: string[] = this.uri.endsWith('/chat/records/access') && this.body ? (JSON.parse(this.body).recordIds ?? []) : []
      return { statusCode: 200, data: { accessible: asked.filter((id) => id !== CLOSED), accessibleUrls: [], unmatchedUrls: [], revisions: {} }, msg: '' } as any
    })
  }

  afterEach(() => {
    sinon.restore()
    resetVisibility()
  })

  for (const route of Object.keys(ROUTES) as Route[]) {
    for (const [answers, deps, kept] of WITHOUT_LABELS) {
      it(`${route}, ${answers}: an answer hidden from you stays hidden, and no other one is, whatever others write while your page is read`, async () => {
        start(route)
        configureVisibility(deps as never)
        const otherwise: string[] = []
        for (const [who, userId] of [['a reader', READER], ['the owner, who lost the file', OWNER]] as const)
          for (const { turnsBefore, rowsAfter, limit } of PLACES) {
            const chat = [...talk(turnsBefore), ...aboutTheFile(), ...talk(rowsAfter / 2)]
              .map((m) => (m.messageType === 'bot_response' ? { ...m, ...kept } : m))
            // One page begins with the answer, the next older one ends with its card: the rest of the turn is on the other.
            const page = (rowsAfter + 1) / limit
            const quiet = new Map<string, Row>()
            new Chat(chat).stub()
            for (const at of [page + 2, page + 1, page, page - 1].filter((p) => p > 0))
              for (const m of (await open(route, userId, at, limit)).messages) quiet.set(m._id, m)
            const fromTheFile = quiet.get(asStored(chat)[2 * turnsBefore + 2]!._id)!
            expect(fromTheFile.answerHidden, `${who}: the answer from the file, while nobody writes`).to.not.equal(undefined)

            for (const moment of ['after the count', 'after the page is read'] as const)
              for (const n of [1, 2, 3, 4])
                for (const at of [page, page + 1]) {
                  const store = new Chat(chat)
                  store.stub()
                  store.meanwhile(moment, () => store.write(others(n)))
                  const { messages } = await open(route, userId, at, limit)
                  expect(messages).to.have.length(limit)
                  const changed = messages.filter((m) => quiet.has(m._id) && JSON.stringify(m) !== JSON.stringify(quiet.get(m._id)))
                  if (changed.length > 0)
                    otherwise.push(
                      `${who}, ${rowsAfter} messages after it, page ${at} by ${limit}, ${n} arrive ${moment}: ` +
                        changed.map((m) => `${m.messageType} "${m.content}"`).join(', '),
                    )
                }
          }
        expect(otherwise, 'shown otherwise than while nobody writes').to.deep.equal([])
      }).timeout(60_000)
    }

    it(`${route}: page by page, back to its first message, every message comes and none is left out`, async () => {
      start(route)
      const wrong: string[] = []
      for (const length of [6, 21, 57])
        for (const limit of [4, 5])
          for (const moment of ['after the count', 'after the page is read'] as const)
            for (const n of [0, 1, 2, 3]) {
              const store = new Chat(talk(length).slice(0, length))
              store.stub()
              const there = store.rows.map((m) => m._id)
              let thread: string[] = []
              let older = true
              for (let page = 1; older; page += 1) {
                store.meanwhile(moment, () => store.write(others(n)))
                const read = await open(route, READER, page, limit)
                const ids = read.messages.map((m) => String(m._id))
                if (new Set(ids).size !== ids.length) wrong.push(`${length} by ${limit}, ${n} arrive ${moment}: page ${page} holds a message twice`)
                // As the page puts an older one in: what it has already is not put in again.
                thread = [...ids.filter((id) => !thread.includes(id)), ...thread]
                older = read.older
              }
              const all = store.rows.map((m) => m._id)
              const from = all.indexOf(thread[0]!)
              if (thread.join() !== all.slice(from, from + thread.length).join())
                wrong.push(`${length} by ${limit}, ${n} arrive ${moment}: out of order, or with a gap`)
              const missing = there.filter((id) => !thread.includes(id))
              if (missing.length > 0) wrong.push(`${length} by ${limit}, ${n} arrive ${moment}: ${missing.length} never came`)
            }
      expect(wrong).to.deep.equal([])
    }).timeout(60_000)

    // The answer came from the plan. Its asker has it written anew, from nothing closed this time, so everyone may read it.
    for (const [first, labelled] of [['an answer', true], ['an answer from before labels', false]] as const) {
      it(`${route}: ${first} written anew while your page is read shows its new words or none, never the first ones`, async () => {
        start(route)
        configureVisibility({ switchAt: async () => 4_000_000_000_000, labelRule: async () => true, strictLabels: async () => true } as never)
        const label = (ver: string, content: string, records: string[]): Row => ({
          labelVer: ver,
          provenance: {
            v: LABEL_SCHEMA_VERSION, ver, contentHash: labelContentHash(content, []), parents: [], complete: true, tagset: 1, pub: records.length === 0,
            direct: { records, vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] },
          },
        })
        const store = new Chat([
          ...talk(2),
          question('What is the number?', { attachments: labelled ? [] : [{ recordId: CLOSED, recordName: 'plan.pdf' }] }),
          answer(SECRET, { parts: [], ...(labelled && label('6affcc26294022decf219ad2', SECRET, [CLOSED])) }),
        ])
        store.stub()
        const last = store.rows.length - 1
        const anew = () => {
          store.rows[last] = { ...store.rows[last], content: 'Ten.', ...label('6affcc26294022decf219ad3', 'Ten.', []) }
        }
        const shown = async (userId: string) => (await open(route, userId, 1, 20)).messages[last]!
        expect((await shown(READER)).answerHidden, 'the first one is hidden from the reader').to.not.equal(undefined)

        store.meanwhile('after the page is read', anew)
        const meanwhile = await shown(READER)
        expect(JSON.stringify(meanwhile)).to.not.contain(SECRET)
        expect(meanwhile.answerHidden).to.deep.include({ reason: 'access_check_unavailable' })
        expect(await shown(READER), 'the next time').to.include({ content: 'Ten.' }).and.not.have.property('answerHidden')
      })
    }
  }
})
