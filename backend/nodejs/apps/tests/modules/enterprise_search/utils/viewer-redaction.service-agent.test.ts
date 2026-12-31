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
  sourcesGivenBy,
  viewerOf,
  type Readable,
  type ViewerMessage,
} from '../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { setConversationRepository } from '../../../../src/libs/repositories/conversation'
import { accessCheckBreakers } from '../../../../src/modules/enterprise_search/utils/access-check-breaker'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { answersWithoutLabels } from '../helpers/unlabelled-store'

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
  known.asAgents = new Map([[SVC, agentOpening([AGENT_READ, NAMED, FILE, NOT_LABELLED])]])
  return known
}
/** What the agent was found to open of the records, all of them asked about. */
const agentOpening = (opens: string[], over: Partial<Readable> = {}): Readable => {
  const agent = newReadable()
  for (const id of [AGENT_READ, NAMED, FILE, NOT_LABELLED]) agent.asked.add(`i:${id}`)
  for (const id of opens) agent.ids.add(id)
  return { ...agent, ...over }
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
  (await redactMessagesFor(appConfig, viewerOf(viewer, ORG), rows, ownerOf, { known, agentKey: SVC, ...(agentChat && { agentChat }) }))[1]

describe("the per-record view of a service agent's answer, read by its asker", () => {
  beforeEach(() => setConversationRepository({ listLabelledAnswers: answersWithoutLabels, listRedactedRecordIds: async () => [] } as never))
  afterEach(() => setConversationRepository())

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
        setConversationRepository({ listLabelledAnswers: answersWithoutLabels, listRedactedRecordIds: async () => [], sourcesReadOf: async () => new Map() } as never)
        const told = async (citations: unknown[], opens: string[]) => {
          const known = knownFor(opens)
          const rows = [plain, read({ citations, sourcesRead: both })]
          return (await historyForModel(appConfig, viewerOf(ASKER, ORG), rows, known, { agentKey: SVC, ownerId: ASKER })).at(-1)?.content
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

  describe('once the agent itself can no longer open what its run read', () => {
    const UNCONFIRMED = { redacted: true, reason: 'access_check_unavailable' }
    const plain = question({ appliedFilters: undefined })
    const read = (over: Record<string, unknown> = {}) =>
      answer({ provenance: undefined, citations: citing(AGENT_READ), sourcesRead: { recordIds: [AGENT_READ], complete: true, asAgent: true }, ...over })
    const seen = async (rows: ViewerMessage[], agent: Readable | undefined, opts: Record<string, unknown> = {}, opens: string[] = [], viewer = ASKER) => {
      const known = knownFor(opens)
      known.asAgents = new Map(agent === undefined ? [] : [[SVC, agent]])
      const out = await redactMessagesFor(appConfig, viewerOf(viewer, ORG), rows, ownerOf, { known, whole: true, agentChat: true, agentKey: SVC, ...opts })
      return out.map((m) => hiddenOf(m)).at(-1)
    }

    it('closes the answer for its asker, for one who can open the record themselves, and for another reader; it is back with the access', async () => {
      expect(await seen([plain, read()], agentOpening([]))).to.deep.equal(LOST)
      expect(await seen([plain, read()], agentOpening([]), {}, [AGENT_READ])).to.deep.equal(LOST)
      expect(await seen([plain, read()], agentOpening([]), {}, [AGENT_READ], OTHER)).to.deep.equal(LOST)
      expect(await seen([plain, read()], agentOpening([AGENT_READ]))).to.equal(undefined)
      expect(await seen([plain, read()], agentOpening([AGENT_READ]), {}, [AGENT_READ], OTHER)).to.equal(undefined)
    })

    it('closes it for a record it read and did not cite, or where it shows no source', async () => {
      const both = { recordIds: [AGENT_READ, NOT_LABELLED], complete: true, asAgent: true }
      expect(await seen([plain, read({ sourcesRead: both })], agentOpening([AGENT_READ]))).to.deep.equal(LOST)
      expect(await seen([plain, read({ citations: [] })], agentOpening([]))).to.deep.equal(LOST)
    })

    it('what a memory the run was given was learned from is not the agent’s: its asker keeps the answer, another reader must open it', async () => {
      const given = { recordIds: [AGENT_READ, NOT_LABELLED], complete: true, asAgent: true, told: [NOT_LABELLED] }
      const agent = () => agentOpening([AGENT_READ])
      for (const over of [{ sourcesRead: given }, { sourcesRead: given, citations: [] }, { sourcesRead: { ...given, complete: false } }]) {
        const rows = [plain, read(over)]
        expect(await seen(rows, agent(), {}, [NOT_LABELLED])).to.equal(undefined)
        expect(await seen(rows, agentOpening([]), {}, [NOT_LABELLED])).to.deep.equal(LOST)
        expect(await seen(rows, agent(), {}, [AGENT_READ], OTHER)).to.deep.equal(LOST)
      }
      expect(await seen([plain, read({ sourcesRead: given })], agent(), {}, [AGENT_READ, NOT_LABELLED], OTHER)).to.equal(undefined)
      // Cited, it is the asker's to open, as in any answer of theirs.
      const cited = [plain, read({ sourcesRead: given, citations: [...citing(AGENT_READ), ...citing(NOT_LABELLED)] })]
      expect(await seen(cited, agent(), {}, [NOT_LABELLED])).to.equal(undefined)
      expect(await seen(cited, agent())).to.deep.equal(LOST)
    })

    it('nor is it for the answers after it: a later one is not given it as the agent’s', async () => {
      const given = { recordIds: [AGENT_READ, NOT_LABELLED], complete: true, asAgent: true, told: [NOT_LABELLED] }
      const rows = [plain, read({ sourcesRead: given })]
      const sourcesGiven = await sourcesGivenBy(viewerOf(ASKER, ORG), rows, rows, { ownerId: ASKER, agentChat: true, agentKey: SVC })
      expect(sourcesGiven.asAgents).to.deep.equal([{ agentKey: SVC, recordIds: [AGENT_READ] }])
      expect(sourcesGiven.read).to.include(NOT_LABELLED)
      const next = [question({ seq: 3, appliedFilters: undefined }), read({ seq: 4, sourcesGiven })]
      expect(await seen([...rows, ...next], agentOpening([AGENT_READ]), {}, [NOT_LABELLED])).to.equal(undefined)
    })

    it('a deleted record counts only where the answer shows it, or shows no source', async () => {
      const both = { recordIds: [AGENT_READ, NOT_LABELLED], complete: true, asAgent: true }
      const deleted = (id: string) => agentOpening([AGENT_READ, NOT_LABELLED].filter((r) => r !== id), { deleted: new Set([id]) })
      expect(await seen([plain, read({ sourcesRead: both })], deleted(NOT_LABELLED))).to.equal(undefined)
      expect(await seen([plain, read({ sourcesRead: both })], deleted(AGENT_READ))).to.deep.equal(LOST)
      expect(await seen([plain, read({ sourcesRead: both, citations: [] })], deleted(NOT_LABELLED))).to.deep.equal(LOST)
    })

    it('an access check that could not answer for the agent leaves it unconfirmed, never lost; an agent nothing names is lost', async () => {
      // Asked in this read with no answer: it is not asked again.
      const failed: Readable = { ...newReadable(), unsettled: new Set([`i:${AGENT_READ}`]) }
      expect(await seen([plain, read()], failed)).to.deep.equal(UNCONFIRMED)
      expect(await seen([plain, read()], agentOpening([]), { agentKey: undefined })).to.deep.equal(LOST)
      expect(await seen([plain, read()], failed, { fresh: () => true })).to.equal(undefined)
    })

    it('a file an earlier question brought is its asker’s, on this page or before it', async () => {
      const first = question({ _id: 'q0', seq: 1, appliedFilters: undefined, attachments: [{ recordId: FILE, recordName: 'notes.pdf' }] })
      const later = [question({ seq: 3, appliedFilters: undefined }), read({ seq: 4, citations: citing(FILE), sourcesRead: { recordIds: [FILE], complete: true, asAgent: true } })]
      expect(await seen([first, ...later], agentOpening([]), {}, [FILE])).to.equal(undefined)
      const rowsBefore = async () => [first]
      expect(await seen(later, agentOpening([]), { whole: false, rowsBefore }, [FILE])).to.equal(undefined)
      expect(await seen(later, agentOpening([]), { whole: false, rowsBefore: async () => [] }, [FILE])).to.deep.equal(LOST)
      expect(await seen(later, agentOpening([]), { whole: false, rowsBefore: async () => Promise.reject(new Error('down')) }, [FILE])).to.deep.equal(UNCONFIRMED)
    })

    it('a file its asker sent while the agent worked is theirs: shown while they can open it, to the answers after it too', async () => {
      const sent = (over: Record<string, unknown> = {}) =>
        read({
          citations: [],
          sourcesRead: { recordIds: [FILE], complete: true, asAgent: true },
          sourcesGiven: { recordIds: [], complete: true },
          parts: [{ type: 'user_input', content: 'Use this too', messageSeq: 1, runId: 'run-1', attachments: [{ recordId: FILE, recordName: 'notes.pdf' }], ...over }],
        })
      expect(await seen([plain, sent()], agentOpening([]), {}, [FILE])).to.equal(undefined)
      expect(await seen([plain, sent()], agentOpening([]))).to.deep.equal(LOST)
      expect(await seen([plain, sent({ consumed: false })], agentOpening([]), {}, [FILE])).to.deep.equal(LOST)
      const next = [question({ _id: 'q3', seq: 3, appliedFilters: undefined }), read({ _id: 'a4', seq: 4, citations: citing(FILE), sourcesRead: { recordIds: [FILE], complete: true, asAgent: true } })]
      expect(await seen([plain, sent(), ...next], agentOpening([]), {}, [FILE])).to.equal(undefined)
      const rowsBefore = async () => [sent(), plain]
      expect(await seen(next, agentOpening([]), { whole: false, rowsBefore }, [FILE])).to.equal(undefined)
    })

    it('an answer that cites what its asker brought closes once they can’t open it, wherever they brought it', async () => {
      const ofFile = { citations: citing(FILE), sourcesRead: { recordIds: [FILE], complete: true, asAgent: true }, sourcesGiven: { recordIds: [], complete: true } }
      const attachments = [{ recordId: FILE, recordName: 'notes.pdf' }]
      const sent = read({ ...ofFile, parts: [{ type: 'user_input', content: 'Use this too', messageSeq: 1, runId: 'run-1', attachments }] })
      const next = [question({ _id: 'q3', seq: 3, appliedFilters: undefined }), read({ ...ofFile, _id: 'a4', seq: 4 })]
      const filed = question({ _id: 'q0', appliedFilters: undefined, attachments })
      // Sent while the agent answered: for that answer, and the next one on this page or after it.
      for (const [rows, opts] of [
        [[plain, sent], {}],
        [[plain, sent, ...next], {}],
        [next, { whole: false, rowsBefore: async () => [sent, plain] }],
        // Brought by a question on an earlier page, which nothing the answer was given names.
        [next, { whole: false, rowsBefore: async () => [filed] }],
      ] as Array<[ViewerMessage[], Record<string, unknown>]>) {
        expect(await seen(rows, agentOpening([]), opts)).to.deep.equal(LOST)
        expect(await seen(rows, agentOpening([]), opts, [FILE])).to.equal(undefined)
      }
    })

    it('a file they brought on an earlier page is theirs to open, also while the agent can', async () => {
      const ofFile = read({ _id: 'a4', seq: 4, citations: citing(FILE), sourcesRead: { recordIds: [FILE], complete: true, asAgent: true } })
      const next = [question({ _id: 'q3', seq: 3, appliedFilters: undefined }), ofFile]
      const filed = question({ _id: 'q0', appliedFilters: undefined, attachments: [{ recordId: FILE, recordName: 'notes.pdf' }] })
      const page = (rowsBefore: () => Promise<ViewerMessage[]>, opens: string[] = [], viewer = ASKER) =>
        seen(next, agentOpening([FILE]), { whole: false, rowsBefore }, opens, viewer)
      expect(await page(async () => [filed])).to.deep.equal(LOST)
      expect(await page(async () => [filed], [FILE])).to.equal(undefined)
      // Nobody brought it, or someone else did: the agent opens it.
      expect(await page(async () => [plain])).to.equal(undefined)
      expect(await page(async () => [{ ...filed, authorUserId: OTHER } as ViewerMessage])).to.equal(undefined)
      expect(await page(async () => Promise.reject(new Error('down')))).to.deep.equal(UNCONFIRMED)
    })

    it('a file they brought between two turns of the list is theirs to open too; a list that holds every row before it reads none', async () => {
      const ofFile = (seq: number) => read({ _id: `a${seq}`, seq, citations: citing(FILE), sourcesRead: { recordIds: [FILE], complete: true, asAgent: true } })
      const asked = (seq: number) => question({ _id: `q${seq}`, seq, appliedFilters: undefined })
      const filed = question({ _id: 'q9', seq: 9, appliedFilters: undefined, attachments: [{ recordId: FILE, recordName: 'notes.pdf' }] })
      const rowsBefore = sinon.stub().resolves([filed])
      const list = (rows: ViewerMessage[], opens: string[] = []) => seen(rows, agentOpening([FILE, AGENT_READ]), { whole: false, rowsBefore }, opens)
      const turns = [asked(1), read({ _id: 'a2', seq: 2 }), asked(49), ofFile(50)]
      expect(await list(turns)).to.deep.equal(LOST)
      expect(await list(turns, [FILE])).to.equal(undefined)
      rowsBefore.resetHistory()
      expect(await list([asked(1), ofFile(2)])).to.equal(undefined)
      sinon.assert.notCalled(rowsBefore)
    })

    it('one it read of what they brought and does not cite counts too, and a check that could not answer leaves it unconfirmed', async () => {
      const parts = [{ type: 'user_input', content: 'This too', messageSeq: 1, runId: 'run-1', attachments: [{ recordId: FILE, recordName: 'notes.pdf' }] }]
      const both = read({ parts, sourcesRead: { recordIds: [AGENT_READ, FILE], complete: true, asAgent: true } })
      expect(await seen([plain, both], agentOpening([AGENT_READ]))).to.deep.equal(LOST)
      expect(await seen([plain, both], agentOpening([AGENT_READ]), {}, [FILE])).to.equal(undefined)
      const known: Readable = { ...newReadable(), unsettled: new Set([`i:${FILE}`, `i:${AGENT_READ}`]), asAgents: new Map([[SVC, agentOpening([AGENT_READ])]]) }
      expect(await seen([plain, both], undefined, { known })).to.deep.equal(UNCONFIRMED)
    })

    it('a document only the agent can open, sent as an attachment, does not keep the answer once the agent loses it', async () => {
      const attachments = [{ recordId: AGENT_READ, recordName: 'plan.pdf' }]
      const sent = read({ sourcesGiven: { recordIds: [], complete: true }, parts: [{ type: 'user_input', content: 'And this', messageSeq: 1, runId: 'run-1', attachments }] })
      const next = [question({ _id: 'q3', seq: 3, appliedFilters: undefined }), read({ _id: 'a4', seq: 4, sourcesGiven: { recordIds: [], complete: true } })]
      expect(await seen([plain, sent], agentOpening([]))).to.deep.equal(LOST)
      expect(await seen([plain, sent, ...next], agentOpening([]))).to.deep.equal(LOST)
      expect(await seen(next, agentOpening([]), { whole: false, rowsBefore: async () => [sent, plain] })).to.deep.equal(LOST)
    })

    it('what a label says the agent read is the asker’s where they brought it, and a later answer is given it as theirs', async () => {
      const filed = question({ appliedFilters: undefined, attachments: [{ recordId: FILE, recordName: 'notes.pdf' }] })
      const next = [question({ _id: 'q3', seq: 3, appliedFilters: undefined }), answer({ _id: 'a4', seq: 4, citations: citing(FILE), provenance: label(SERVICE, [FILE]) })]
      expect(await seen([filed, ...next], agentOpening([FILE]))).to.deep.equal(LOST)
      expect(await seen([filed, ...next], agentOpening([FILE]), {}, [FILE])).to.equal(undefined)
      const parts = [{ type: 'user_input', content: 'This too', messageSeq: 1, runId: 'run-1', attachments: [{ recordId: FILE, recordName: 'notes.pdf' }] }]
      const rows = [plain, read({ parts, sourcesRead: { recordIds: [AGENT_READ, FILE], complete: true, asAgent: true } })]
      const given = await sourcesGivenBy(viewerOf(ASKER, ORG), rows, rows, { ownerId: ASKER, agentChat: true, agentKey: SVC })
      expect(given.recordIds).to.deep.equal([FILE])
      // Whom to ask about it is told by who reads the answer: its asker, or the agent for anyone else.
      expect(given.asAgents).to.deep.equal([{ agentKey: SVC, recordIds: [AGENT_READ], read: [FILE] }])
    })

    it('a source named with @ that was closed to its asker then may still have been read by the agent: it counts', async () => {
      const named = question({ appliedFilters: { records: [{ id: NAMED, name: 'Named', nodeType: 'record', mentioned: true }] } })
      const sourcesRead = { recordIds: [AGENT_READ, NAMED], complete: true, asAgent: true }
      const sourcesGiven = { recordIds: [], unopened: [NAMED], complete: true }
      const next = [question({ _id: 'q3', seq: 3, appliedFilters: undefined }), read({ _id: 'a4', seq: 4, citations: citing(NAMED), sourcesRead, sourcesGiven: { recordIds: [], complete: true } })]
      for (const cited of [AGENT_READ, NAMED]) {
        const rows = [named, read({ citations: citing(cited), sourcesRead, sourcesGiven })]
        expect(await seen(rows, agentOpening([AGENT_READ])), cited).to.deep.equal(LOST)
        expect(await seen(rows, agentOpening([AGENT_READ]), {}, [NAMED]), cited).to.equal(undefined)
        // A folder the run read from without naming it.
        const unnamed = [named, read({ sourcesGiven })]
        expect(await seen(unnamed, agentOpening([AGENT_READ])), cited).to.deep.equal(LOST)
        expect(await seen([...rows, ...next], agentOpening([AGENT_READ])), cited).to.deep.equal(LOST)
        const given = await sourcesGivenBy(viewerOf(ASKER, ORG), rows, rows, { ownerId: ASKER, agentChat: true, agentKey: SVC })
        expect(given.picked, cited).to.deep.equal([NAMED])
        expect(given, cited).to.not.have.property('unopened')
      }
      // Any other run searched as the asker, so it gave their answer nothing.
      const plainRun = answer({ provenance: undefined, sourcesRead: { recordIds: [], complete: true }, sourcesGiven })
      expect(await seen([named, plainRun], agentOpening([]))).to.equal(undefined)
    })

    it('what its asker brought stays while it is published to them, and is unconfirmed while that can’t be read', async () => {
      const filed = question({ appliedFilters: undefined, attachments: [{ recordId: FILE, recordName: 'notes.pdf' }] })
      const rows = [filed, read({ citations: citing(FILE), sourcesRead: { recordIds: [FILE], complete: true, asAgent: true }, sourcesGiven: { recordIds: [], complete: true } })]
      const known = (over: Partial<Readable>): Readable => ({ ...knownFor(), ...over })
      expect(await seen(rows, undefined, { known: known({ published: new Set([FILE]) }) })).to.equal(undefined)
      expect(await seen(rows, undefined, { known: known({ publishedUnread: new Set([FILE]) }) })).to.deep.equal(UNCONFIRMED)
      expect(await seen(rows, undefined, { known: known({}) })).to.deep.equal(LOST)
    })

    it('many closed answers on a page: the chat before it is read once, and each is told lost', async () => {
      const page = Array.from({ length: 20 }, (_v, i) => read({ _id: `a${100 + i}`, seq: 100 + i, sourcesGiven: { recordIds: [], complete: true } }))
      const rowsBefore = sinon.stub().resolves([])
      const known = knownFor()
      known.asAgents = new Map([[SVC, agentOpening([])]])
      const out = await redactMessagesFor(appConfig, viewerOf(ASKER, ORG), page, ownerOf, { known, agentChat: true, agentKey: SVC, rowsBefore })
      expect(out.map(hiddenOf)).to.deep.equal(page.map(() => LOST))
      expect(rowsBefore.callCount).to.equal(1)
      expect(rowsBefore.firstCall.args.slice(0, 2)).to.deep.equal([ROOM, 119])
    })

    it('what a later question brings does not open an answer given before it, on this page or before it', async () => {
      const later = question({ _id: 'q3', seq: 3, appliedFilters: undefined, attachments: [{ recordId: AGENT_READ, recordName: 'plan.pdf' }] })
      const known = knownFor([AGENT_READ])
      known.asAgents = new Map([[SVC, agentOpening([])]])
      const view = async (rows: ViewerMessage[], opts: Record<string, unknown>) =>
        (await redactMessagesFor(appConfig, viewerOf(ASKER, ORG), rows, ownerOf, { known, agentChat: true, agentKey: SVC, ...opts })).map(hiddenOf)
      expect((await view([plain, read(), later], { whole: true }))[1]).to.deep.equal(LOST)
      const none = { sourcesGiven: { recordIds: [], complete: true } }
      const last = read({ _id: 'a9', seq: 9, ...none })
      expect(await view([read(none), last], { rowsBefore: async () => [later, plain] })).to.deep.equal([LOST, undefined])
    })

    it('an answer from before runs said whom they read as closes once neither the agent nor the reader can open it', async () => {
      const older = read({ citations: [], sourcesRead: { recordIds: [AGENT_READ], complete: true } })
      expect(await seen([plain, older], agentOpening([]))).to.deep.equal(LOST)
      expect(await seen([plain, older], agentOpening([AGENT_READ]))).to.equal(undefined)
      expect(await seen([plain, older], agentOpening([]), {}, [AGENT_READ])).to.equal(undefined)
    })

    describe('an answer cut off before its end, with what its run had read by then', () => {
      // As it is saved: the steps keep their summaries, and the list is never complete.
      const cutOff = read({
        status: 'stopped',
        content: 'The launch moved',
        citations: undefined,
        sourcesRead: { recordIds: [AGENT_READ], complete: false, asAgent: true },
        sourcesGiven: { recordIds: [], complete: true },
        parts: [
          { type: 'tool_call', toolCallId: 'c1', toolName: 'retrieval_search', status: 'completed', resultSummary: 'Retrieved 3 blocks from 2 records' },
          { type: 'text', content: 'The launch moved' },
        ],
      })

      it('is shown, and given to the next turn, while the agent can open it', async () => {
        const rows = [plain, cutOff]
        const told = async (agent: Readable) => {
          const known = knownFor()
          known.asAgents = new Map([[SVC, agent]])
          return (await historyForModel(appConfig, viewerOf(ASKER, ORG), rows, known, { agentKey: SVC, ownerId: ASKER }))[1]?.content
        }
        expect(await seen(rows, agentOpening([]))).to.deep.equal(LOST)
        expect(await seen(rows, agentOpening([AGENT_READ]))).to.equal(undefined)
        expect(await told(agentOpening([]))).to.equal('')
        expect(await told(agentOpening([AGENT_READ]))).to.equal('The launch moved')
        const given = await sourcesGivenBy(viewerOf(ASKER, ORG), rows, rows, { ownerId: ASKER, agentChat: true, agentKey: SVC })
        expect(given.asAgents).to.deep.equal([{ agentKey: SVC, recordIds: [AGENT_READ] }])
      })
    })

    describe('an older stopped answer, from before the AI service said what its run read', () => {
      const step = { type: 'tool_call', toolCallId: 'c1', toolName: 'retrieval_search', status: 'completed', resultPreview: `Record ID: ${AGENT_READ}\nThe launch moved to May.` }
      const stopped = (over: Record<string, unknown> = {}) =>
        read({ status: 'stopped', content: 'The launch moved', citations: undefined, sourcesRead: undefined, sourcesGiven: { recordIds: [], complete: true }, parts: [step, { type: 'text', content: 'The launch moved' }], ...over })

      it('is judged by the records its steps name: shown while the agent or its asker can open them', async () => {
        expect(await seen([plain, stopped()], agentOpening([]))).to.deep.equal(LOST)
        expect(await seen([plain, stopped()], agentOpening([AGENT_READ]))).to.equal(undefined)
        expect(await seen([plain, stopped()], agentOpening([]), {}, [AGENT_READ])).to.equal(undefined)
        expect(await seen([plain, stopped()], { ...newReadable(), unsettled: new Set([`i:${AGENT_READ}`]) })).to.deep.equal(UNCONFIRMED)
      })

      it('goes to the next turn as the chat shows it, and an answer made from it follows the agent', async () => {
        const rows = [plain, stopped()]
        const told = async (agent: Readable) => {
          const known = knownFor()
          known.asAgents = new Map([[SVC, agent]])
          return (await historyForModel(appConfig, viewerOf(ASKER, ORG), rows, known, { agentKey: SVC, ownerId: ASKER }))[1]?.content
        }
        expect(await told(agentOpening([]))).to.equal('')
        expect(await told(agentOpening([AGENT_READ]))).to.equal('The launch moved')
        const given = await sourcesGivenBy(viewerOf(ASKER, ORG), rows, rows, { ownerId: ASKER, agentChat: true, agentKey: SVC })
        expect(given.asAgents).to.deep.equal([{ agentKey: SVC, recordIds: [AGENT_READ] }])
      })

      it('a source named with @ that was closed to its asker then counts, in an agent’s chat only', async () => {
        const picked = question({ appliedFilters: { records: [{ id: NAMED, name: 'Named', nodeType: 'record', mentioned: true }] } })
        const rows = [picked, stopped({ parts: [], sourcesGiven: { recordIds: [], unopened: [NAMED], complete: true } })]
        expect(await seen(rows, agentOpening([NAMED]))).to.deep.equal(LOST)
        expect(await seen(rows, agentOpening([NAMED]), { agentChat: false, agentKey: undefined })).to.equal(undefined)
        const given = await sourcesGivenBy(viewerOf(ASKER, ORG), rows, rows, { ownerId: ASKER, agentChat: true, agentKey: SVC })
        expect(given.picked).to.deep.equal([NAMED])
      })
    })

    describe('in a chat two people write in, what one brought', () => {
      const named = question({ appliedFilters: { records: [{ id: NAMED, name: 'Named', nodeType: 'record', mentioned: true }] } })
      const theirs = question({ _id: 'q3', seq: 3, appliedFilters: undefined, authorUserId: OTHER })
      const reply = (over: Record<string, unknown> = {}) =>
        read({ _id: 'a4', seq: 4, requestedBy: OTHER, citations: citing(NAMED), sourcesRead: { recordIds: [NAMED], complete: true, asAgent: true }, sourcesGiven: { recordIds: [], complete: true }, ...over })

      for (const [what, over] of Object.entries({
        'that cites it': {},
        'that only read it': { citations: [] },
        'a label names it for': { provenance: label(SERVICE, [NAMED]) },
      })) {
        it(`an answer to the other ${what} stays while the agent or they can open it`, async () => {
          const rowsBefore = async () => [named]
          for (const [rows, opts] of [
            [[named, theirs, reply(over)], {}],
            [[theirs, reply(over)], { whole: false, rowsBefore }],
          ] as Array<[ViewerMessage[], Record<string, unknown>]>) {
            expect(await seen(rows, agentOpening([NAMED]), opts, [], OTHER)).to.equal(undefined)
            expect(await seen(rows, agentOpening([]), opts, [NAMED], OTHER)).to.equal(undefined)
            expect(await seen(rows, agentOpening([]), opts, [], OTHER)).to.deep.equal(LOST)
          }
        })
      }

      it('is still theirs alone in an answer to whoever brought it', async () => {
        const mine = { ...theirs, appliedFilters: named.appliedFilters }
        expect(await seen([named, mine, reply()], agentOpening([NAMED]), {}, [], OTHER)).to.deep.equal(LOST)
        expect(await seen([named, mine, reply()], agentOpening([]), {}, [NAMED], OTHER)).to.equal(undefined)
      })

      it('goes to the other’s next turn by the same rule', async () => {
        const rows = [named, theirs, reply()]
        const told = async (agent: Readable, opens: string[] = []) => {
          const known = knownFor(opens)
          known.asAgents = new Map([[SVC, agent]])
          return (await historyForModel(appConfig, viewerOf(OTHER, ORG), rows, known, { agentKey: SVC, ownerId: ASKER }))[2]?.content
        }
        expect(await told(agentOpening([NAMED]))).to.equal(answer().content)
        expect(await told(agentOpening([]), [NAMED])).to.equal(answer().content)
        expect(await told(agentOpening([]))).to.equal('')
        const given = await sourcesGivenBy(viewerOf(OTHER, ORG), rows, rows, { ownerId: ASKER, agentChat: true, agentKey: SVC })
        expect(given.recordIds).to.deep.equal([])
        expect(given.asAgents).to.deep.equal([{ agentKey: SVC, recordIds: [NAMED] }])
      })

      it('goes to the other’s next turn by the same rule where its label names it too, also for a stopped answer whose steps alone name it', async () => {
        const labelled = { ...label(SERVICE), direct: { ...label(SERVICE).direct, records: [NAMED] } }
        const cut = {
          requestedBy: ASKER,
          status: 'stopped',
          citations: undefined,
          sourcesRead: undefined,
          sourcesGiven: undefined,
          parts: [
            { type: 'tool_call', toolCallId: 'c1', toolName: 'retrieval_search', status: 'completed', resultPreview: `Record ID: ${NAMED}\nThe launch moved to May.` },
            { type: 'text', content: answer().content },
          ],
        }
        for (const provenance of [undefined, labelled]) {
          const rows = [named, { ...theirs, authorUserId: ASKER }, reply({ ...cut, provenance })]
          const told = async (agentOpens: string[], opens: string[] = []) => {
            const known = knownFor(opens)
            known.asAgents = new Map([[SVC, agentOpening(agentOpens)]])
            return (await historyForModel(appConfig, viewerOf(OTHER, ORG), rows, known, { agentKey: SVC, ownerId: ASKER }))[2]?.content
          }
          const what = provenance === undefined ? 'no label' : 'its label names the file'
          expect(await told([]), what).to.equal('')
          expect(await told([NAMED]), what).to.equal(answer().content)
          expect(await told([], [NAMED]), what).to.equal(answer().content)
        }
      })
    })

    it('what was made from it closes with it and is not given to the model; both are back with the access', async () => {
      const rows = [plain, read({ sourcesGiven: { recordIds: [], complete: true } })]
      const given = await sourcesGivenBy(viewerOf(ASKER, ORG), rows, rows, { ownerId: ASKER, agentChat: true, agentKey: SVC })
      expect(given.asAgents).to.deep.equal([{ agentKey: SVC, recordIds: [AGENT_READ] }])
      const repeat = answer({ _id: 'a4', seq: 4, provenance: undefined, content: 'Again.', sourcesRead: { recordIds: [], complete: true }, sourcesGiven: given })
      const chat = [...rows, question({ _id: 'q3', seq: 3, appliedFilters: undefined }), repeat]
      expect(await seen(chat, agentOpening([]))).to.deep.equal(LOST)
      expect(await seen(chat, agentOpening([AGENT_READ]))).to.equal(undefined)
      const told = async (agent: Readable) => {
        const known = knownFor()
        known.asAgents = new Map([[SVC, agent]])
        return (await historyForModel(appConfig, viewerOf(ASKER, ORG), chat, known, { agentKey: SVC, ownerId: ASKER })).filter((m) => m.messageType === 'bot_response').map((m) => m.content)
      }
      expect(await told(agentOpening([]))).to.deep.equal(['', ''])
      expect(await told(agentOpening([AGENT_READ]))).to.deep.equal([answer().content, 'Again.'])
    })
  })

  it('a record deleted and removed everywhere counts as closed to the agent: the other answers go to the model as their text', async () => {
    setConversationRepository({ listLabelledAnswers: answersWithoutLabels, listRedactedRecordIds: async () => [AGENT_READ] } as never)
    const emptied = answer({ content: '', sourceRemoved: true, provenance: undefined, sourcesRead: { recordIds: [AGENT_READ], complete: true, asAgent: true }, sourcesGiven: { recordIds: [], complete: true } })
    const other = answer({
      _id: 'a4',
      seq: 4,
      provenance: undefined,
      citations: citing(NAMED),
      sourcesRead: { recordIds: [NAMED], complete: true },
      sourcesGiven: { recordIds: [], complete: true },
      parts: [{ type: 'tool_call', toolCallId: 'c1', toolName: 'retrieval_search', status: 'completed', resultPreview: 'The launch moved to May.' }],
    })
    const rows = [question({ appliedFilters: undefined }), emptied, question({ _id: 'q3', seq: 3, appliedFilters: undefined }), other]
    const told = async (agentOpens: string[]) => {
      const known = knownFor([NAMED])
      known.asAgents = new Map([[SVC, agentOpening(agentOpens)]])
      const out = (await historyForModel(appConfig, viewerOf(ASKER, ORG), rows, known, { agentKey: SVC, ownerId: ASKER }))[3]
      return { content: out?.content, result: (out?.parts?.[0] as { resultPreview?: string } | undefined)?.resultPreview }
    }
    expect(await told([])).to.deep.equal({ content: answer().content, result: undefined })
    expect(await told([AGENT_READ])).to.deep.equal({ content: answer().content, result: 'The launch moved to May.' })
  })

  it('leaves the history sent to the model as it was: there the label decides (#7345)', async () => {
    const out = await historyForModel(appConfig, viewerOf(ASKER, ORG), [question(), answer()], knownFor(), { agentKey: undefined, ownerId: ASKER })

    expect(hiddenOf(out[1])).to.deep.equal(LOST)
  })
})

describe("the history sent to a person's model, each answer by its own asker", () => {
  // An answer hidden from this person is asked for its label too: a later one may repeat it.
  beforeEach(() => setConversationRepository({ listLabelledAnswers: answersWithoutLabels, listRedactedRecordIds: async () => [], listMessages: async () => [] } as never))
  afterEach(() => setConversationRepository())
  const read = { recordIds: [AGENT_READ], complete: true, asAgent: true }
  const plain = question({ appliedFilters: undefined })
  const given = async (over: Record<string, unknown>, opens: string[] = [], owner = ASKER) =>
    (await historyForModel(appConfig, viewerOf(ASKER, ORG), [plain, answer({ provenance: undefined, sourcesRead: read, ...over })], knownFor(opens), { agentKey: SVC, ownerId: owner }))[1]!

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
      const [, seen] = await redactMessagesFor(appConfig, viewerOf(ASKER, ORG), [plain, row], (m) => rowAuthorOf(m as never, messageActor(m, owner)), { known: knownFor(), agentKey: SVC })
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

  describe("in an agent's chat, whose rows that name nobody are the owner's", () => {
    beforeEach(() => setConversationRepository({ listLabelledAnswers: answersWithoutLabels, listRedactedRecordIds: async () => [] } as never))
    afterEach(() => setConversationRepository())

    const unnamed = { authorUserId: undefined, requestedBy: undefined }
    const theirQuestion = question({ ...unnamed, appliedFilters: undefined })
    /** An older stopped answer of the owner's: only its steps say what its run read. */
    const stopped = (id: string, over: Record<string, unknown> = {}) =>
      answer({
        ...unnamed,
        provenance: undefined,
        status: 'stopped',
        content: 'The launch moved',
        parts: [
          { type: 'tool_call', toolCallId: 'c1', toolName: 'retrieval_search', status: 'completed', resultPreview: `Record ID: ${id}\nThe launch moved to May.` },
          { type: 'text', content: 'The launch moved' },
        ],
        ...over,
      })
    const told = async (rows: ViewerMessage[], agentOpens: string[], over: Partial<Readable> = {}, owner = OTHER) => {
      const known = { ...knownFor(), ...over }
      known.asAgents = new Map([[SVC, agentOpening(agentOpens)]])
      return (await historyForModel(appConfig, viewerOf(ASKER, ORG), rows, known, { agentKey: SVC, ownerId: owner })).map((m) => m.content)
    }

    it("leaves out the owner's answer whose steps name a record the agent lost, though it is published to this person", async () => {
      const mine = question({ _id: 'q3', seq: 3, appliedFilters: undefined })
      const published = { published: new Set([AGENT_READ]) }
      for (const over of [{}, { sourcesGiven: { recordIds: [], complete: true } }, { citations: undefined }]) {
        const rows = [theirQuestion, stopped(AGENT_READ, over), mine]
        expect((await told(rows, [], published))[1], JSON.stringify(over)).to.equal('')
        expect((await told(rows, [], published, ASKER))[1], 'their own, in a chat of theirs').to.equal('The launch moved')
      }
      expect((await told([theirQuestion, stopped(AGENT_READ), mine], [AGENT_READ]))[1]).to.equal('The launch moved')
    })

    for (const [whose, by] of Object.entries({ 'names nobody': {}, 'names the owner': { requestedBy: OTHER } }))
      it(`leaves out such an answer that ${whose} for a file neither the agent nor this person can open, also where its label names it`, async () => {
        const filed = question({ ...unnamed, appliedFilters: undefined, attachments: [{ recordId: FILE, recordName: 'notes.pdf' }] })
        const later = question({ ...unnamed, _id: 'q3', seq: 3, appliedFilters: undefined })
        const labelled = { ...label(SERVICE), direct: { ...label(SERVICE).direct, records: [FILE] } }
        for (const provenance of [undefined, labelled]) {
          const rows = [filed, later, stopped(FILE, { _id: 'a4', seq: 4, provenance, ...by })]
          expect((await told(rows, []))[2], JSON.stringify(provenance)).to.equal('')
          expect((await told(rows, [FILE]))[2], JSON.stringify(provenance)).to.equal('The launch moved')
        }
      })

    it("keeps this person's own answer for what the owner brought while the agent can open it", async () => {
      const filed = question({ ...unnamed, appliedFilters: undefined, attachments: [{ recordId: FILE, recordName: 'notes.pdf' }] })
      const mine = question({ _id: 'q3', seq: 3, appliedFilters: undefined })
      for (const citations of [[], citing(FILE)]) {
        const reply = answer({ _id: 'a4', seq: 4, provenance: undefined, citations, sourcesRead: { recordIds: [FILE], complete: true, asAgent: true }, sourcesGiven: { recordIds: [], complete: true } })
        const rows = [filed, mine, reply]
        expect((await told(rows, [FILE]))[2]).to.equal(answer().content)
        expect((await told(rows, []))[2]).to.equal('')
        expect((await told(rows, [FILE], {}, ASKER))[2], 'what they brought themself').to.equal('')
        const given = await sourcesGivenBy(viewerOf(ASKER, ORG), rows, rows, { ownerId: OTHER, agentChat: true, agentKey: SVC })
        expect(given.recordIds).to.deep.equal([])
        expect(given.asAgents?.map((part) => part.agentKey)).to.deep.equal([SVC])
      }
    })
  })

  it('gives nothing of what an agent read where neither the answer nor its chat names the agent: no one can be asked, now or later', async () => {
    const [, out] = await historyForModel(appConfig, viewerOf(ASKER, ORG), [plain, answer({ provenance: undefined, sourcesRead: read })], knownFor(), { agentKey: undefined, ownerId: ASKER })
    expect(out?.content).to.equal('')
    expect(hiddenOf(out)).to.deep.equal({ redacted: true, reason: 'no_longer_accessible' })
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
  const read = async (agents: Array<{ key: string; kind: string }>, chat: Record<string, unknown> = { sessionType: 'agent', agentKey: SVC }, over: Record<string, unknown> = {}, agentOpens: string[] = []) => {
    const store = new InMemoryChatStore()
    store.install()
    const backend = new FakeAIBackend()
    backend.install()
    // The asker opens nothing the agent knows.
    backend.replyWith(/\/api\/v1\/chat\/records\/access$/, ({ body }) => ({
      status: 200,
      body: { ...(body.agentKey !== undefined && { agentKey: body.agentKey }), accessible: body.agentKey === SVC ? agentOpens : [], accessibleUrls: [], unmatchedUrls: [] },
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
      ...over,
    })
    const out = await redactConversationFor(ai.appConfig, viewerOf(ASKER_ID, ORG_ID), {
      ...(session.toObject() as object),
      messages: store.messagesOf(session._id),
    } as never)
    return ((out as { messages: Array<Record<string, unknown>> }).messages).find((m) => String(m._id) === String(written._id))
  }

  it('closes once the agent can no longer open what its run read, and is back with the access', async () => {
    const over = { sourcesRead: { recordIds: [AGENT_READ], complete: true, asAgent: true }, sourcesGiven: { recordIds: [], complete: true } }
    expect(hiddenOf(await read(SERVICE, undefined, over, []))).to.include({ redacted: true })
    sinon.restore()
    accessCheckBreakers.reset()
    expect(hiddenOf(await read(SERVICE, undefined, over, [AGENT_READ]))).to.equal(undefined)
  })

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
