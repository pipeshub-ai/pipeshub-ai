/**
 * An answer of a run that called a dashboard tool stays with the person who asked until they share it, as one of the other
 * tool that counts does: its text may hold the dashboard's title, a filter value, a person's name and a number, or say that
 * nothing was found, and no list of records stands for those. So the lists an answer keeps never open it, whatever they say:
 * whole, empty, missing, or that they name everything. The same goes for the answer of a turn about an open dashboard that called
 * no tool: the model was told what the dashboard says, so its list is left open and it is marked as its asker's. Shared, its text is theirs to read, and never the dashboard itself,
 * the calls that made it or the reasoning.
 *
 * Each path a stored answer takes to somebody else, or to somebody else's model, is taken by a reader who can open
 * everything the answer read and by one who can open nothing.
 */
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { AIServiceCommand } from '../../../src/libs/commands/ai_service/ai.service.command'
import { setConversationRepository } from '../../../src/libs/repositories/conversation'
import { asOfItsOwner } from '../../../src/libs/repositories/conversation/chat-files'
import type { AppConfig } from '../../../src/modules/tokens_manager/config/config'
import { labelContentHash } from '../../../src/modules/enterprise_search/services/conversation/privacy/label'
import {
  configureVisibility,
  consentedView,
  includableRows,
  readerView,
  resetVisibility,
  widenOK,
  type ReaderSession,
} from '../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import type { IMessage } from '../../../src/modules/enterprise_search/types/conversation.interfaces'
import { copySessionUpToMessage, createCompareBranch } from '../../../src/modules/enterprise_search/utils/fork-conversation'
import { chatsShowingWords } from '../../../src/modules/enterprise_search/utils/shown-matches'
import { formatPreviousConversations } from '../../../src/modules/enterprise_search/utils/utils'
import { historyForModel, newReadable, redactMessagesFor, sourcesGivenBy, turnLabelMayLack, viewerOf, type Readable } from '../../../src/modules/enterprise_search/utils/viewer-redaction'
import { asRequestUser } from '../../helpers/request-org-context'
import { InMemoryChatStore, oid } from './controller/chat-test-harness'
import { BOB, CAROL, DANA, ORG, R, R2, ROOM, T1, answer, given, nextId, room, share, world, type Row } from './services/conversation/privacy/share-world'

const TITLE = 'Zanzibar title'
const VALUE = 'Zanzibar label'
const PERSON = 'Zanzibar Quill'
/** What a model may write after a preview: the title, a filter value, a person and a number. */
const SAID = `I suggested "${TITLE}": 4182 tickets labelled ${VALUE} for ${PERSON}.`
const DEFINITION = {
  schemaVersion: 1,
  title: TITLE,
  queries: { q: { where: [{ field: 'labels', in: [VALUE] }, { person: { role: 'assignee', ids: ['u-priya-5'] } }] } },
  tiles: [{ type: 'number', title: TITLE, width: 'third', query: 'q' }],
}
/** Of these nobody but the asker is ever given a word, shared or not. */
const NEVER = ['u-priya-5', 'dpr_1', 'dashboard_proposal', 'dashboards__', 'narration', 'I should']

const call = (toolName: string) => ({
  type: 'tool_call', toolCallId: `call-${toolName}`, toolName, displayName: 'Suggested a dashboard', status: 'completed',
  args: JSON.stringify({ definition: DEFINITION }), argsSummary: `narration ${TITLE}`,
  resultPreview: `{"counts":"narration ${PERSON}"}`, resultSummary: `narration ${TITLE}: 4182`,
})
const FINAL = { type: 'text', content: SAID, isFinal: true }
const PROPOSAL = { type: 'dashboard_proposal', proposalId: 'dpr_1', definition: DEFINITION }
const STEPS = [
  { type: 'reasoning', content: `I should call it ${TITLE}` },
  { type: 'text', content: `narration: ${TITLE}` },
  call('dashboards__preview'),
  call('dashboards__propose'),
]
const PARTS = [...STEPS, FINAL, PROPOSAL]

const WHOLE = { recordIds: [R], complete: true, callsCounted: true, memories: false }
const EMPTY = { ...WHOLE, recordIds: [] }
const LEFT_OPEN = { ...EMPTY, complete: false }
/** What a record query's figures rest on is named in full: such an answer alone shows to whoever can open all of it. */
const TALLIED = { ...WHOLE, tallied: [R] }
const FIGURES = { sourcesRead: TALLIED, sourcesGiven: { ...EMPTY } }
const QUERY = { type: 'tool_call', toolCallId: 'call-query', toolName: 'knowledgegraph__find_records', status: 'completed', args: '{}' }
const NAMES_ALL = { sourcesRead: { ...WHOLE, allNamed: true }, sourcesGiven: WHOLE }
interface Shape {
  lists?: { sourcesRead?: unknown; sourcesGiven?: unknown }
  /** The records its label names. */
  labelled?: string[]
  parts?: unknown[]
  /** Marked as resting on something only its asker has. */
  personal?: boolean
  more?: Record<string, unknown>
}
const SHAPES: Record<string, Shape> = {
  'a list that is whole': { lists: { sourcesRead: WHOLE, sourcesGiven: WHOLE } },
  'a list left open, as this build stores it': { lists: { sourcesRead: { ...WHOLE, complete: false }, sourcesGiven: WHOLE } },
  'a zero, and an empty list': { lists: { sourcesRead: EMPTY, sourcesGiven: EMPTY }, labelled: [] },
  'a zero, and no list': { labelled: [] },
  'no list of what it read': { lists: { sourcesGiven: WHOLE } },
  'a list no build writes': { lists: { sourcesRead: 'all of it', sourcesGiven: WHOLE } },
  'lists that say they name everything': { lists: NAMES_ALL },
  'empty lists that say so': { lists: { sourcesRead: { ...EMPTY, allNamed: true }, sourcesGiven: EMPTY }, labelled: [] },
  'the steps of a sub-agent': { lists: NAMES_ALL, parts: [{ type: 'sub_agent', parts: PARTS }, FINAL] },
  'the suggestion, and none of its calls': { lists: NAMES_ALL, parts: [FINAL, PROPOSAL] },
  'a preview, and no suggestion': { lists: NAMES_ALL, parts: [...STEPS.slice(0, 3), FINAL] },
  'a record query beside it, all its figures rest on named': { lists: FIGURES, parts: [QUERY, ...PARTS] },
  'the same, and lists that say they name everything': { lists: { ...FIGURES, sourcesRead: { ...TALLIED, allNamed: true } }, parts: [QUERY, ...PARTS] },
  'a record query that failed, all named': { lists: FIGURES, parts: [{ ...QUERY, status: 'failed' }, ...PARTS] },
  'a record query, and a sub-agent that previewed': { lists: FIGURES, parts: [QUERY, { type: 'sub_agent', parts: STEPS }, FINAL] },
  'talk of an open dashboard, and no tool': { lists: { sourcesRead: LEFT_OPEN, sourcesGiven: EMPTY }, labelled: [], parts: [FINAL], personal: true },
  'the same, and no list of what it was given': { lists: { sourcesRead: LEFT_OPEN }, labelled: [], parts: [FINAL], personal: true },
  'the same beside a search': { lists: { sourcesRead: { ...WHOLE, complete: false }, sourcesGiven: EMPTY }, parts: [{ ...QUERY, toolName: 'knowledgegraph__search' }, FINAL], personal: true },
  'the same beside a record query, whose figures are all named': { lists: { sourcesRead: { ...TALLIED, complete: false }, sourcesGiven: EMPTY }, parts: [QUERY, FINAL], personal: true },
  'a run that was stopped': { lists: { sourcesRead: WHOLE, sourcesGiven: WHOLE }, more: { status: 'stopped' } },
  'a run that failed': { lists: { sourcesRead: WHOLE, sourcesGiven: WHOLE }, more: { messageType: 'error' } },
}

/** Dana's answer with the dashboard it suggested, stored with a label or without. */
const suggested = ({ lists = {}, labelled = [R], parts = PARTS, personal = false, more = {} }: Shape, labels = true): Row => {
  const row = answer(SAID, DANA, { direct: { records: labelled, ...(personal && { personal: [DANA] }) }, ...lists })
  const provenance = { ...(row.provenance as object), contentHash: labelContentHash(SAID, parts) }
  return { ...row, parts, ...(labels ? { provenance } : { provenance: undefined }), ...more }
}
/** One that every list calls open: only the steps say what it is. */
const open = (labels = true): Row => suggested(SHAPES['lists that say they name everything']!, labels)
const figures = (labels = true): Row => suggested(SHAPES['a record query beside it, all its figures rest on named']!, labels)
/** The answer of a run that asked the record query alone: the same words, and no dashboard. */
const counted = (labels = true): Row => suggested({ lists: FIGURES, parts: [QUERY, FINAL] }, labels)
const question = (content: string, by: string): Row => ({
  _id: nextId(), sessionId: ROOM, orgId: ORG, messageType: 'user_query', content, requestedBy: by, authorUserId: by, createdAt: T1,
})

/** Rows as a store gives them, each with its place in the chat. */
const placed = (rows: Row[]): Row[] => rows.map((row, at) => ({ seq: at + 1, ...row }) as Row)

const holds = (given: unknown, words: string[]): string[] => words.filter((word) => JSON.stringify(given ?? null).includes(word))
/** Neither the text nor anything of the dashboard. */
const nothingOfIt = (given: unknown, where: string): void => {
  expect(holds(given, [TITLE, VALUE, PERSON, '4182', ...NEVER]), where).to.deep.equal([])
}
/** The text, and nothing beside it. */
const textAlone = (given: unknown, where: string): void => {
  expect(JSON.stringify(given), where).to.include('Zanzibar title')
  expect(holds(given, NEVER), where).to.deep.equal([])
}

const appConfig = { aiBackend: 'http://localhost:8000', jwtSecret: 'j', scopedJwtSecret: 's' } as unknown as AppConfig
const READERS = [['who opens all it read', CAROL], ['who opens nothing', BOB]] as const
const OPENS: Record<string, string[]> = { [DANA]: [R, R2], [CAROL]: [R], [BOB]: [] }

describe('an answer that suggested a dashboard, on its way to somebody else', () => {
  let asking: string = CAROL
  let stored: Row[] = []
  // The store gives a row for each answer it still has; one it has no row of is unconfirmed, and hides whatever it holds.
  const listLabelledAnswers = async () => stored.map(({ seq, labelVer, label, sourcesRead }) => ({ seq, labelVer, label, sourcesRead }))
  beforeEach(() => {
    resetVisibility()
    configureVisibility({ sharedText: (text) => text })
    sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async () =>
      ({ statusCode: 200, data: { accessible: OPENS[asking], accessibleUrls: [], unmatchedUrls: [], deleted: [] }, msg: '' }) as never)
    setConversationRepository({ listLabelledAnswers, listRedactedRecordIds: async () => [], listMessageLabels: async () => new Map() } as never)
  })
  afterEach(() => {
    resetVisibility()
    setConversationRepository(undefined)
    sinon.restore()
  })

  const read = async (who: string, session: ReaderSession, rows: Row[], labels: boolean, strict = true): Promise<Row[]> => {
    asking = who
    rows = stored = placed(rows)
    const { rows: shown } = await readerView({ userId: who, orgId: ORG, member: true }, session, rows, {
      deps: { ...world(rows).deps, labelRule: async () => labels, strictLabels: async () => strict, rowsUpTo: async () => [] },
      member: true,
      // As the chat page and the archive pass it.
      perRecordView: async <M extends object>(asked: M[], known: Readable): Promise<M[]> =>
        (await redactMessagesFor(appConfig, viewerOf(who, ORG), asked as never[], (m) => String((m as Row).requestedBy ?? session.userId), { known })) as M[],
    })
    return shown as Row[]
  }
  /** What the model is told of the chat when `who` asks next. */
  const told = async (who: string, rows: Row[], labels: boolean, replyTargetId?: string, strict = true) => {
    asking = who
    rows = stored = placed(rows)
    const filtered = await historyForModel(appConfig, viewerOf(who, ORG), rows as never[], newReadable(), { agentKey: undefined, ownerId: DANA })
    const given = await includableRows({ userId: who, orgId: ORG, member: true }, room, filtered as unknown as Row[], {
      deps: { ...world(rows).deps, labelRule: async () => labels, strictLabels: async () => strict }, member: true, unfiltered: rows, ...(replyTargetId !== undefined && { replyTargetId }),
    })
    return { filtered, turns: formatPreviousConversations(given as unknown as IMessage[]) }
  }

  for (const [build, labels, strict] of [
    ['in a build whose answers carry a label', true, true],
    ['in one that asks each record as well as the label', true, false],
    ['in a build whose answers carry no label', false, true],
  ] as const) {
    describe(build, () => {
      it('the answer of a record query alone, with the same words, is shown to who opens all it rests on: this is the way to be kept shut', async () => {
        const rows = [question('My tickets?', DANA), counted(labels)]
        const [, shown] = await read(CAROL, room, rows, labels, strict)
        expect(shown?.content).to.equal(SAID)
        expect(JSON.stringify((await told(CAROL, rows, labels, String(rows[1]!._id), strict)).turns), 'their model, of a reply to it').to.include(SAID.slice(-30))
        nothingOfIt((await read(BOB, room, rows, labels, strict))[1], 'who opens nothing')
      })

      for (const [name, shape] of Object.entries(SHAPES)) {
        for (const [who, reader] of READERS) {
          it(`${name}: a member ${who} is shown nothing of it, and their model is told nothing`, async () => {
            const rows = [question('My tickets?', DANA), suggested(shape, labels)]
            const [, shown] = await read(reader, room, rows, labels, strict)
            nothingOfIt(shown, 'the page and the archive')
            for (const reply of [undefined, String(rows[1]!._id)]) {
              const { filtered, turns } = await told(reader, rows, labels, reply, strict)
              nothingOfIt(filtered, 'the filtered history')
              nothingOfIt(turns, reply === undefined ? 'the model' : 'the model, of a reply to it')
            }
          })
        }

        it(`${name}: its asker reads it whole`, async () => {
          const row = suggested(shape, labels)
          const [, shown] = await read(DANA, room, [question('My tickets?', DANA), row], labels)
          expect(shown?.parts).to.deep.equal(row.parts)
          expect(shown?.content).to.equal(SAID)
        })
      }

      it('what the asker was answered next is not shown to anybody else either, and is to them: it may repeat it', async () => {
        const first = open(labels)
        // As a turn stores what it was given when an earlier answer read what no list names.
        const next = answer('As I said, 4182.', DANA, { parents: [given(first)], sourcesRead: EMPTY, sourcesGiven: { recordIds: [R], readCut: true, complete: true } })
        const rows = [question('My tickets?', DANA), first, question('How many again?', DANA), labels ? next : { ...next, provenance: undefined }]
        for (const [, reader] of READERS) {
          const shown = await read(reader, room, rows, labels)
          nothingOfIt([shown[1], shown[3]], 'the page')
          nothingOfIt((await told(reader, rows, labels)).turns, 'the model')
        }
        const own = await read(DANA, room, rows, labels)
        expect([own[1]?.content, own[3]?.content]).to.deep.equal([SAID, 'As I said, 4182.'])
      })

      it('nor is a record query they asked next, which may repeat it: its own figures are all named, and what it was given is not', async () => {
        for (const [name, shape] of Object.entries(SHAPES)) {
          const first = suggested(shape, labels)
          const before = [question('My tickets?', DANA), first]
          // As a turn stores it: what the answers before it, as its person has them, were made from.
          const sourcesGiven = await sourcesGivenBy(viewerOf(DANA, ORG), before, before, { ownerId: DANA })
          const [text, parts] = ['As I said, 4182.', [QUERY, { ...FINAL, content: 'As I said, 4182.' }]]
          const row = answer(text, DANA, { direct: { records: [R] }, parents: [given(first)], sourcesRead: TALLIED, sourcesGiven })
          const next = { ...row, parts, provenance: { ...(row.provenance as object), contentHash: labelContentHash(text, parts) } } as Row
          const rows = [...before, question('How many again?', DANA), labels ? next : { ...next, provenance: undefined }]
          for (const [, reader] of READERS) {
            const shown = await read(reader, room, rows, labels, strict)
            nothingOfIt([shown[1], shown[3]], `the page: ${name}`)
            nothingOfIt((await told(reader, rows, labels, undefined, strict)).turns, `the model: ${name}`)
          }
          expect((await read(DANA, room, rows, labels, strict))[3]?.content, name).to.equal('As I said, 4182.')
        }
      })

      it("who takes over a deleted person's chats is not shown it", async () => {
        // Rows of a chat's owner may name nobody: after a hand-over they are still the earlier owner's.
        const row = { ...open(labels), seq: 2 } as Row
        delete row.requestedBy
        const named = asOfItsOwner(row, { ownerId: CAROL, handedOver: [{ from: DANA, seq: 5, at: T1 }] } as never)
        const [shown] = await read(CAROL, { ...room, userId: CAROL }, [named], labels)
        nothingOfIt(shown, "the heir's page")
      })
    })
  }

  it('the search of a chat that was taken over does not find it by its words', async () => {
    for (const [made, who, found] of [
      [open, CAROL, []], [open, DANA, [ROOM]], [figures, CAROL, []], [figures, DANA, [ROOM]], [counted, CAROL, [ROOM]],
    ] as const) {
      const row = { ...made(), seq: 2 } as Row
      const rows = (stored = [{ ...question('My tickets?', DANA), seq: 1 }, row])
      asking = who
      setConversationRepository({
        listLabelledAnswers, listRedactedRecordIds: async () => [],
        listMessagesOfSessions: async () => new Map([[ROOM, rows.map((dto) => ({ dto }))]]),
      } as never)
      configureVisibility({ ...world(rows).deps, labelRule: async () => true, rowsUpTo: async () => [], chats: async () => new Map([[ROOM, { ...room, userId: who }]]) })
      const matches = await chatsShowingWords({ orgId: ORG, userId: who }, 'zanzibar', [{ _id: String(row._id), sessionId: ROOM, seq: 2 }] as never)
      expect(matches, `${who === DANA ? 'its asker' : 'the heir'}: ${made.name}`).to.deep.equal(found)
    }
  })

  it("what its run left, such as the state a coding engine goes on from, is not taken into somebody else's turn", () => {
    expect(turnLabelMayLack(counted()), 'a record query alone').to.equal(false)
    for (const [name, shape] of Object.entries(SHAPES)) expect(turnLabelMayLack(suggested(shape)), name).to.equal(true)
  })

  describe('once its asker shared it', () => {
    for (const [who, reader] of READERS) {
      it(`a member ${who} reads its text, and so does their model`, async () => {
        for (const [name, shape] of Object.entries(SHAPES).filter(([, { more }]) => more?.messageType !== 'error')) {
          const rows = [question('My tickets?', DANA), share(suggested(shape))]
          const [, shown] = await read(reader, room, rows, true)
          expect(shown?.content, name).to.equal(SAID)
          textAlone(shown, `the page: ${name}`)
          const { filtered, turns } = await told(reader, rows, true)
          expect(holds(filtered, NEVER), `the filtered history: ${name}`).to.deep.equal([])
          textAlone(turns, `the model: ${name}`)
        }
      })
    }

    it('it cannot be opened to everybody, though an answer of the other tool that counts can: nobody can say who may read what it tells', async () => {
      const using = (toolName: string): Row => suggested({ lists: { sourcesRead: WHOLE, sourcesGiven: WHOLE }, parts: [{ type: 'tool_call', toolName }, FINAL] })
      const may = async (row: Row) => (await widenOK(row, String(row.labelVer), 'everyone', { session: room, deps: world([row]).deps })).ok
      expect(await may(using('knowledgegraph__search')), 'a search').to.equal(true)
      expect(await may(using('knowledgegraph__find_records')), 'a record query whose list is whole').to.equal(true)
      expect(await may(figures())).to.equal(false)
      expect(await may(using('dashboards__preview'))).to.equal(false)
      expect(await may(open())).to.equal(false)
    })

    it('also in another chat, where a copy of it stands', () => {
      textAlone(consentedView(share(open()) as never, { sharedText: (text) => text }), 'the shared answer')
      const copy = { ...share(open()), messageType: 'shared_answer', sharedFrom: { on: { records: [R] } } }
      textAlone(consentedView(copy as never, { sharedText: (text) => text }), 'its copy')
    })
  })

  describe('a copy of the chat', () => {
    const roomOf = (made: () => Row = open) => {
      configureVisibility({
        labelRule: async () => true,
        readable: async (_who, ids) => ({ readable: new Set(ids), asked: new Set(ids), deleted: new Set<string>(), failed: false, validUntil: Date.now() + 30_000 }),
      })
      setConversationRepository(undefined)
      const store = new InMemoryChatStore()
      store.install()
      const [orgId, owner, bob] = [oid(), oid(), oid()]
      const source = store.addSession({ orgId, userId: owner, initiator: owner, title: 'Room', sessionType: 'chat', isShared: true, sharedWith: [{ userId: bob, accessLevel: 'write' }] })
      store.addMessage(source, { messageType: 'user_query', content: 'My tickets?', authorUserId: bob })
      const fields = Object.fromEntries(Object.entries(made()).filter(([key]) => !['_id', 'sessionId', 'orgId'].includes(key)))
      const at = store.addMessage(source, { ...fields, requestedBy: bob } as never)
      return { store, orgId, owner, bob, source, at }
    }

    for (const made of [open, figures]) it(`a fork has nothing of another person's, and all of the forker's own (${made.name})`, async () => {
      const { store, orgId, owner, bob, source, at } = roomOf(made)
      const fork = async (who: unknown) => {
        const fork = await asRequestUser({ orgId: String(orgId) }, () => copySessionUpToMessage(source, String(at._id), String(who), String(orgId), { sessionType: 'chat' }))
        return store.messagesOf(fork.conversation._id)
      }
      nothingOfIt(await fork(owner), "the owner's fork")
      expect(JSON.stringify(await fork(bob))).to.include('dpr_1').and.include(TITLE)
    })

    for (const made of [open, figures]) it(`nor has a branch to compare models (${made.name})`, async () => {
      const { store, orgId, owner, source } = roomOf(made)
      const next = store.addMessage(source, { messageType: 'user_query', content: 'And now?', authorUserId: owner })
      const branch = await asRequestUser({ orgId: String(orgId) }, () =>
        createCompareBranch(source as never, { _id: String(next._id), seq: (next as unknown as { seq: number }).seq }, String(owner), String(orgId)))
      nothingOfIt(store.messagesOf(branch.conversation._id), 'the branch')
    })
  })
})
