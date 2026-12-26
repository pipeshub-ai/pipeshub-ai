import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { Types } from 'mongoose'
import { FakeAIBackend, InMemoryChatStore } from '../controller/chat-test-harness'
import { labelContentHash } from '../../../../src/modules/enterprise_search/services/conversation/privacy/label'
import { configureVisibility, resetVisibility, rowAuthorOf } from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import {
  historyForModel,
  messageActor,
  newReadable,
  redactConversationFor,
  redactMessagesFor,
  viewerOf,
  type Readable,
  type ViewerMessage,
} from '../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { setConversationRepository } from '../../../../src/libs/repositories/conversation'
import { accessCheckBreakers } from '../../../../src/modules/enterprise_search/utils/access-check-breaker'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'

/**
 * A service agent's run searches as the agent, and the people who can use the agent read what it found. Its asker's
 * own answer is not hidden for what the run read as the agent (its label's `saVrids`) or for the agent's own knowledge
 * in its question's filters (`mentioned: false`), which the asker may never have been able to open. What the asker
 * brought themself still counts: a source named with @, a file. Any other run's answer, and another reader, are judged
 * as before. Read as an agent's chat (`agentChat`), the asker's own answer of any agent is judged without the agent's
 * knowledge in its question's filters too: the run only narrowed its search to it.
 */

const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const ROOM = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const ASKER = 'd00000000000000000000001'
const OTHER = 'c00000000000000000000002'
const SVC = 'svc-agent'
const TEAM_APP = 'app-team'
const TEAM_KB = 'kb-someone-else'
const AGENT_READ = 'rec-agent-read'
const NAMED = 'rec-named'
const FILE = 'rec-file'
const NOT_LABELLED = 'rec-not-labelled'
const LOST = { redacted: true, reason: 'no_longer_accessible' }
const appConfig: any = undefined

const AGENT_FILTERS = {
  apps: [{ id: TEAM_APP, name: 'Team app', nodeType: 'app', mentioned: false }],
  kb: [{ id: TEAM_KB, name: 'Their KB', nodeType: 'kb', mentioned: false }],
}

/** Every record asked about, settled: the asker opens only `opens`. */
const knownFor = (opens: string[] = []): Readable => {
  const known = newReadable()
  for (const id of [TEAM_APP, TEAM_KB, AGENT_READ, NAMED, FILE, NOT_LABELLED]) known.asked.add(`i:${id}`)
  for (const id of opens) known.ids.add(id)
  return known
}
const ownerOf = (m: ViewerMessage): string | undefined =>
  (m as { authorUserId?: string }).authorUserId ?? (m as { requestedBy?: string }).requestedBy

const label = (agents: Array<{ key: string; kind: string }>, saVrids: string[] = []) => ({
  v: 5,
  direct: { records: [], vrids: [], nodes: [], saVrids, personal: [], agents, chat: [], projects: [], marks: [] },
  parents: [],
  complete: true,
  tagset: 2,
  pub: false,
})
const SERVICE = [{ key: SVC, kind: 'service' }]
const CONFIG = [{ key: 'helper-agent', kind: 'config' }]

const question = (over: Record<string, unknown> = {}): ViewerMessage & Record<string, unknown> => ({
  _id: 'q1',
  sessionId: ROOM,
  seq: 1,
  messageType: 'user_query',
  content: 'What changed in the launch plan?',
  authorUserId: ASKER,
  appliedFilters: AGENT_FILTERS,
  ...over,
})
const answer = (over: Record<string, unknown> = {}): ViewerMessage & Record<string, unknown> => ({
  _id: 'a2',
  sessionId: ROOM,
  seq: 2,
  messageType: 'bot_response',
  content: "I couldn't find any changes to the launch plan.",
  requestedBy: ASKER,
  citations: [],
  provenance: label(SERVICE),
  ...over,
})
const citing = (recordId: string) => [{ citationData: { metadata: { recordId } } }]

const hiddenOf = (m: object | undefined) => (m as { answerHidden?: unknown } | undefined)?.answerHidden
const asker = async (rows: ViewerMessage[], known = knownFor(), viewer = ASKER, agentChat = false) =>
  (await redactMessagesFor(appConfig, viewerOf(viewer, ORG), rows, ownerOf, { known, ...(agentChat && { agentChat }) }))[1]

describe("the per-record view of a service agent's answer, read by its asker", () => {
  it('shows the answer when only the agent’s own knowledge in its question’s filters is unreadable to them', async () => {
    const shown = await asker([question(), answer()])

    expect(hiddenOf(shown)).to.equal(undefined)
    expect((shown as ViewerMessage).content).to.equal("I couldn't find any changes to the launch plan.")
  })

  it('hides it when the question names with @ a source the asker cannot open', async () => {
    const named = question({
      appliedFilters: { ...AGENT_FILTERS, records: [{ id: NAMED, name: 'Named', nodeType: 'record', mentioned: true }] },
    })

    expect(hiddenOf(await asker([named, answer()]))).to.deep.equal(LOST)
  })

  it('hides it when the question carries a file the asker can no longer open', async () => {
    const filed = question({ attachments: [{ recordId: FILE, recordName: 'notes.pdf' }] })

    expect(hiddenOf(await asker([filed, answer()]))).to.deep.equal(LOST)
  })

  it('shows it when it cites a record the run read as the agent, which the asker cannot open', async () => {
    const shown = await asker([question(), answer({ citations: citing(AGENT_READ), provenance: label(SERVICE, [AGENT_READ]) })])

    expect(hiddenOf(shown)).to.equal(undefined)
  })

  it('shows it when its reference data names a record the run read as the agent', async () => {
    const shown = await asker([
      question(),
      answer({ referenceData: [{ recordId: AGENT_READ, name: 'Plan' }], provenance: label(SERVICE, [AGENT_READ]) }),
    ])

    expect(hiddenOf(shown)).to.equal(undefined)
  })

  describe('whose `sourcesRead` says the run read as the agent, with no label', () => {
    const read = (over: Record<string, unknown> = {}) =>
      answer({
        provenance: undefined,
        citations: citing(AGENT_READ),
        sourcesRead: { recordIds: [AGENT_READ], complete: true, asAgent: true },
        ...over,
      })

    it('shows it to its asker only', async () => {
      const plain = question({ appliedFilters: undefined })

      expect(hiddenOf(await asker([plain, read()]))).to.equal(undefined)
      expect(hiddenOf(await asker([plain, read()], knownFor(), OTHER))).to.deep.equal(LOST)
    })

    describe('beside a record an earlier turn told it', () => {
      afterEach(() => setConversationRepository())

      const both = { recordIds: [AGENT_READ, NOT_LABELLED], complete: true, asAgent: true, told: [NOT_LABELLED] }
      const plain = question({ appliedFilters: undefined })

      it('counts that record as any other of the asker’s, whether the answer shows no source or cites it', async () => {
        for (const citations of [[], citing(NOT_LABELLED)]) {
          const rows = [plain, read({ citations, sourcesRead: both })]
          expect(hiddenOf(await asker(rows))).to.deep.equal(LOST)
          // What the agent read stays the agent's.
          expect(hiddenOf(await asker(rows, knownFor([NOT_LABELLED])))).to.equal(undefined)
        }
      })

      it('leaves the answer out of a model’s history once the asker cannot open that record', async () => {
        setConversationRepository({ listRedactedRecordIds: async () => [], sourcesReadOf: async () => new Map() } as never)
        const told = async (citations: unknown[], opens: string[]) => {
          const known = knownFor(opens)
          const rows = [plain, read({ citations, sourcesRead: both })]
          return (await historyForModel(appConfig, viewerOf(ASKER, ORG), ASKER, rows, known)).at(-1)?.content
        }
        for (const citations of [[], citing(NOT_LABELLED)]) {
          expect(await told(citations, [])).to.equal('')
          expect(await told(citations, [NOT_LABELLED])).to.equal(answer().content)
        }
      })
    })

    it('hides it when the asker attached that file or named it with @, or it cites a record the run did not read so', async () => {
      const filed = question({ appliedFilters: undefined, attachments: [{ recordId: AGENT_READ, recordName: 'plan.pdf' }] })
      const named = question({ appliedFilters: { records: [{ id: AGENT_READ, name: 'Plan', nodeType: 'record', mentioned: true }] } })

      expect(hiddenOf(await asker([filed, read()]))).to.deep.equal(LOST)
      expect(hiddenOf(await asker([named, read()]))).to.deep.equal(LOST)
      expect(hiddenOf(await asker([question({ appliedFilters: undefined }), read({ citations: citing(NOT_LABELLED) })]))).to.deep.equal(LOST)
    })

    it('asks another reader about a file the asker uploaded, whether the answer cites it or only read it', async () => {
      const sourcesRead = { recordIds: [AGENT_READ, FILE], complete: true, asAgent: true }
      // The file came with an earlier question, before this page: only the answer's own list names it here.
      const later = question({ appliedFilters: undefined })
      for (const citations of [citing(FILE), citing(AGENT_READ), []]) {
        const rows = [later, read({ citations, sourcesRead })]
        expect(hiddenOf(await asker(rows, knownFor([AGENT_READ]), OTHER))).to.deep.equal(LOST)
        expect(hiddenOf(await asker(rows, knownFor([AGENT_READ, FILE]), OTHER))).to.equal(undefined)
      }
      const filed = question({ appliedFilters: undefined, attachments: [{ recordId: FILE, recordName: 'notes.pdf' }] })
      const own = read({ citations: citing(FILE), sourcesRead })
      expect(hiddenOf(await asker([filed, own], knownFor([FILE])))).to.equal(undefined)
      expect(hiddenOf(await asker([filed, own]))).to.deep.equal(LOST)
    })
  })

  it('hides it when it cites a record its label does not say the agent read, and the asker cannot open', async () => {
    const out = await asker([question(), answer({ citations: citing(NOT_LABELLED), provenance: label(SERVICE, [AGENT_READ]) })])

    expect(hiddenOf(out)).to.deep.equal(LOST)
  })

  it('hides the same cited record on an answer no service agent wrote (an ordinary agent’s)', async () => {
    const out = await asker([question(), answer({ citations: citing(AGENT_READ), provenance: label(CONFIG, [AGENT_READ]) })])

    expect(hiddenOf(out)).to.deep.equal(LOST)
  })

  it('hides an ordinary agent’s answer whose question’s filters the asker cannot open, read as no agent’s chat', async () => {
    expect(hiddenOf(await asker([question(), answer({ provenance: label(CONFIG) })]))).to.deep.equal(LOST)
  })

  it('hides an answer with no label whose question’s filters the asker cannot open, read as no agent’s chat', async () => {
    expect(hiddenOf(await asker([question(), answer({ provenance: undefined })]))).to.deep.equal(LOST)
  })

  it('still hides it from another reader who cannot open the agent’s knowledge', async () => {
    expect(hiddenOf(await asker([question(), answer()], knownFor(), OTHER))).to.deep.equal(LOST)
  })

  describe('read as an agent’s chat (`agentChat`)', () => {
    // As the harness stores any answer: its label names no agent.
    const harnessLabel = { ...label([]), complete: false, incomplete: ['harness_label_incomplete'] }

    for (const [name, provenance] of [
      ['an ordinary agent’s', label(CONFIG)],
      ['the harness’s (no agent named)', harnessLabel],
      ['an unlabelled', undefined],
    ] as const) {
      it(`shows the asker ${name} answer when only the agent’s knowledge in its question’s filters is unreadable`, async () => {
        expect(hiddenOf(await asker([question(), answer({ provenance })], knownFor(), ASKER, true))).to.equal(undefined)
      })
    }

    it('still hides a record the answer cites that the asker cannot open', async () => {
      const out = await asker([question(), answer({ citations: citing(NOT_LABELLED), provenance: harnessLabel })], knownFor(), ASKER, true)

      expect(hiddenOf(out)).to.deep.equal(LOST)
    })

    it('still hides it from another reader who cannot open the agent’s knowledge', async () => {
      expect(hiddenOf(await asker([question(), answer({ provenance: harnessLabel })], knownFor(), OTHER, true))).to.deep.equal(LOST)
    })
  })

  it('leaves the history sent to the model as it was: there the label decides (#7345)', async () => {
    const out = await historyForModel(appConfig, viewerOf(ASKER, ORG), ASKER, [question(), answer()], knownFor())

    expect(hiddenOf(out[1])).to.deep.equal(LOST)
  })
})

describe("the history sent to a person's model, each answer by its own asker", () => {
  const read = { recordIds: [AGENT_READ], complete: true, asAgent: true }
  const plain = question({ appliedFilters: undefined })
  const given = async (over: Record<string, unknown>, opens: string[] = [], owner = ASKER) =>
    (await historyForModel(appConfig, viewerOf(ASKER, ORG), owner, [plain, answer({ provenance: undefined, sourcesRead: read, ...over })], knownFor(opens)))[1]!

  for (const [how, citations] of [['cites', citing(AGENT_READ)], ['read and does not cite', []]] as const)
    for (const by of ['requestedBy', 'senderId'])
      it(`leaves out another person's answer (${by}) for a record it ${how} that this person cannot open`, async () => {
        const out = await given({ citations, requestedBy: undefined, [by]: OTHER })
        expect(out.content).to.equal('')
        expect(hiddenOf(out)).to.deep.equal(LOST)
      })

  it("takes a row that names nobody for the chat owner's, whoever asks now", async () => {
    expect((await given({ requestedBy: undefined }, [], OTHER)).content).to.equal('')
    expect((await given({}, [], OTHER)).content, 'their own answer in it').to.not.equal('')
  })

  it("leaves out what the page leaves out, and goes by a row's note of who said it too: another person's or nobody's", async () => {
    const appearance = async (over: Record<string, unknown>, owner: string) => {
      const row = answer({ provenance: undefined, sourcesRead: read, ...over })
      const [, seen] = await redactMessagesFor(appConfig, viewerOf(ASKER, ORG), [plain, row], (m) => rowAuthorOf(m as never, messageActor(m, owner)), { known: knownFor() })
      return hiddenOf(seen) === undefined
    }
    const notes = [undefined, null, ASKER, OTHER]
    for (const citations of [[], citing(AGENT_READ)])
      for (const requestedBy of [undefined, ASKER, OTHER])
        for (const copied of [undefined, true])
          for (const owner of [ASKER, OTHER])
            for (const noted of notes) {
              const over = { citations, requestedBy, copied, ...(noted !== undefined && { metadata: { partAuthorId: noted } }) }
              const what = JSON.stringify({ over, owner })
              const told = (await given(over, [], owner)).content !== ''
              const page = await appearance(over, owner)
              // A copy that names nobody and has no note of who said it: the page takes it for the owner's, a model is not given it.
              const nobodys = copied === true && requestedBy === undefined && noted === undefined
              if (!nobodys && (noted === undefined || noted === ASKER)) expect(told, what).to.equal(page)
              else expect(told, what).to.equal(false)
            }
  })

  it("keeps another person's answer whose every record this person can open", async () => {
    expect((await given({ requestedBy: OTHER, citations: citing(AGENT_READ) }, [AGENT_READ])).content).to.not.equal('')
  })

  it("takes a copied row with neither a name nor a note for nobody's: it stays only while this person can open all it read", async () => {
    const copy = { copied: true, requestedBy: undefined, sourcesGiven: { recordIds: [], complete: true } }
    for (const citations of [[], citing(AGENT_READ)]) {
      expect((await given({ ...copy, sourcesGiven: undefined, citations }, [AGENT_READ])).content, 'one that does not say what its run was given').to.equal('')
      expect((await given({ ...copy, citations })).content).to.equal('')
      expect((await given({ ...copy, citations }, [AGENT_READ])).content).to.not.equal('')
    }
    const notAll = { sourcesRead: { recordIds: [], complete: false } }
    expect((await given({ ...copy, ...notAll })).content, 'one that does not say all it read').to.equal('')
    expect((await given({ requestedBy: undefined, ...notAll })).content, 'the same, not copied').to.not.equal('')
  })

  it("keeps the person's own answer for what the agent read, cited or not, and one that names nobody", async () => {
    for (const over of [{ citations: citing(AGENT_READ) }, {}, { requestedBy: undefined }, { copied: true, requestedBy: undefined, metadata: { partAuthorId: ASKER } }])
      expect((await given(over)).content, JSON.stringify(over)).to.not.equal('')
  })
})

describe("a service agent's answer in its asker's conversation (redactConversationFor)", () => {
  const ai = { appConfig: { aiBackend: 'http://ai.test', iamBackend: 'http://iam.test', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' } as never }
  const ASKER_ID = new Types.ObjectId().toHexString()
  const ORG_ID = new Types.ObjectId().toHexString()
  const TEXT = "I couldn't find any changes to the launch plan."

  beforeEach(() => {
    configureVisibility({ switchAt: async () => undefined, labelRule: async () => true, closures: undefined })
    accessCheckBreakers.reset()
    registerAppUpstreams(ai.appConfig)
  })
  afterEach(() => {
    sinon.restore()
    resetVisibility()
    registerUpstreams({})
  })

  /** The live case: the agent's knowledge in the question's filters, no citation, a label only its asker may rely on. */
  const read = async (agents: Array<{ key: string; kind: string }>, chat: Record<string, unknown> = { sessionType: 'agent', agentKey: SVC }) => {
    const store = new InMemoryChatStore()
    store.install()
    const backend = new FakeAIBackend()
    backend.install()
    // The asker opens nothing the agent knows.
    backend.replyWith(/\/api\/v1\/chat\/records\/access$/, () => ({
      status: 200,
      body: { accessible: [], accessibleUrls: [], unmatchedUrls: [] },
    }))
    const session = store.addSession({ orgId: ORG_ID, userId: ASKER_ID, initiator: ASKER_ID, ...chat, isShared: false, sharedWith: [], aclVersion: 0 })
    store.addMessage(session, { messageType: 'user_query', content: 'What changed in the launch plan?', authorUserId: ASKER_ID, appliedFilters: AGENT_FILTERS })
    const labelVer = new Types.ObjectId().toHexString()
    const written = store.addMessage(session, {
      messageType: 'bot_response',
      content: TEXT,
      requestedBy: ASKER_ID,
      labelVer,
      // Incomplete: no other reader may rely on it, so the asker's answer takes the per-record view.
      provenance: { ...label(agents), ver: labelVer, contentHash: labelContentHash(TEXT, undefined), complete: false },
    })
    const out = await redactConversationFor(ai.appConfig, viewerOf(ASKER_ID, ORG_ID), {
      ...(session.toObject() as object),
      messages: store.messagesOf(session._id),
    } as never)
    return ((out as { messages: Array<Record<string, unknown>> }).messages).find((m) => String(m._id) === String(written._id))
  }

  it('shows the asker their own service agent answer', async () => {
    const shown = await read(SERVICE)

    expect(shown).to.not.have.property('answerHidden')
    expect(shown?.content).to.equal(TEXT)
  })

  it('shows a project member their own answer when the project has a source they cannot open', async () => {
    const shown = await read([], { projectId: new Types.ObjectId().toHexString() })

    expect(shown).to.not.have.property('answerHidden')
    expect(shown?.content).to.equal(TEXT)
  })

  it('hides it in a chat of neither an agent nor a project: the asker picked those sources', async () => {
    expect(await read([], {})).to.have.property('answerHidden')
  })

  it('shows the asker an ordinary agent’s answer too: in an agent’s chat its filters are the agent’s knowledge', async () => {
    const shown = await read(CONFIG)

    expect(shown).to.not.have.property('answerHidden')
    expect(shown?.content).to.equal(TEXT)
  })
})
