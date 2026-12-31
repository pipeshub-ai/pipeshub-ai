import { expect } from 'chai'
import { setConversationRepository } from '../../../../../../src/libs/repositories/conversation'
import {
  readerView,
  resetVisibility,
  type Reader,
  type ReaderRow,
  type ReaderSession,
  type VisibilityDeps,
} from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { VerdictStore } from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/verdict-store'
import { newReadable } from '../../../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { labelContentHash } from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/label'

/**
 * Where answers go by their labels, a record published to a reader counts for the answers they asked for. No label hides
 * an answer from its own asker (`visibleRows`): the per-record view decides it after, so these go through both, as a page
 * does.
 */

const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const ROOM = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const ASKER = 'd00000000000000000000001'
const OTHER = 'c00000000000000000000002'
const T0 = new Date('2026-10-01T10:00:00Z')
const T1 = new Date('2026-10-02T10:00:00Z')
const VER = '00000000000000000000000f'
const TEXT = 'It says hello.'
const question = { _id: '000000000000000000000009', sessionId: ROOM, orgId: ORG, seq: 1, messageType: 'user_query', content: 'q', requestedBy: ASKER, createdAt: T1 }
const session: ReaderSession = { _id: ROOM, orgId: ORG, userId: ASKER, sharedWith: [{ userId: OTHER, accessLevel: 'write', addedAt: T0 }] }

const answer = (over: Record<string, unknown> = {}): ReaderRow & Record<string, unknown> => {
  const parts = [{ type: 'text', content: TEXT }]
  return {
    _id: '00000000000000000000000a',
    sessionId: ROOM,
    orgId: ORG,
    seq: 2,
    messageType: 'bot_response',
    requestedBy: ASKER,
    content: TEXT,
    citations: [{ citationId: 'c-1', citationData: { _id: 'c-1', chunkIndex: 1, metadata: { recordId: 'rec-1' } } }],
    sourcesRead: { recordIds: ['rec-1'], complete: true },
    sourcesGiven: { recordIds: [], complete: true },
    parts,
    labelVer: VER,
    provenance: {
      v: 5, ver: VER, contentHash: labelContentHash(TEXT, parts), parents: [], complete: true, tagset: 1, pub: true,
      direct: { records: ['rec-1'], vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] },
    },
    createdAt: T1,
    ...over,
  }
}

/** The answers a test's page was read from, and their versions as the store gives them. */
let stored: ReaderRow[] = []
const listLabelledAnswers = async () =>
  stored.flatMap((r) => (r.messageType === 'bot_response' || r.messageType === 'error' ? [{ seq: r.seq as number, labelVer: r.labelVer as string }] : []))

/** What the page gives `userId` of the answer: that it is shown, or why not. */
const seenBy = async (userId: string, said: { open?: string[]; published?: string[]; publishedUnread?: string[]; agents?: boolean }, row = answer(), before: ReaderRow[] = [], asked: object = question) => {
  stored = [...before, row]
  const deps: Partial<VisibilityDeps> = {
    readable: async (_who, ids) => ({
      readable: new Set(said.open),
      asked: new Set(ids),
      deleted: new Set(),
      published: new Set(said.published),
      publishedUnread: new Set(said.publishedUnread),
      failed: false,
      validUntil: Date.now() + 30_000,
    }),
    labels: async (_org, ids) => new Map([row, ...before].filter((r) => ids.includes(String(r._id))).map((r) => [String(r._id), r])),
    canUseAgent: async () => said.agents,
    audiences: async (_org, ids) => new Map(ids.map((id) => [id, 0])),
    runs: async () => [],
    sharedText: (text) => text,
    switchAt: async () => T0.getTime(),
    labelRule: async () => true,
    store: new VerdictStore(),
  }
  const reader: Reader = { userId, orgId: ORG, member: true }
  const known = {
    ...newReadable(),
    ids: new Set(said.open),
    asked: new Set(['i:rec-1']),
    published: new Set(said.published),
    publishedUnread: new Set(said.publishedUnread),
  }
  const { rows } = await readerView(reader, session, [asked as typeof question, row], { deps, member: true, known })
  const shown = rows[1] as { content?: string; citations?: unknown[]; answerHidden?: { reason?: string } }
  if (shown.answerHidden === undefined) {
    expect(shown.content).to.equal(TEXT)
    return 'shown'
  }
  expect(JSON.stringify(shown)).to.not.include(TEXT)
  expect(shown.citations ?? []).to.deep.equal([])
  return shown.answerHidden.reason
}

const LOST = 'no_longer_accessible'
const UNCONFIRMED = 'access_check_unavailable'

describe('a labelled answer made from a published record', () => {
  beforeEach(() => setConversationRepository({ listLabelledAnswers, listRedactedRecordIds: async () => [] } as never))
  afterEach(() => {
    setConversationRepository()
    resetVisibility()
  })

  it('its asker reads it while the record is published to them, and not after', async () => {
    expect(await seenBy(ASKER, { published: ['rec-1'] })).to.equal('shown')
    expect(await seenBy(ASKER, {})).to.equal(LOST)
  })

  it('one to a question kept with what its Slack thread said is its asker’s alone, and nobody’s in a copy that may be anyone’s', async () => {
    const asked = { ...question, content: 'Slack thread context:\nBob: 40.\n\nCurrent slack message/query: And now?' }
    const open = { open: ['rec-1'] }
    const inChat = (metadata: object) =>
      setConversationRepository({ listLabelledAnswers, listRedactedRecordIds: async () => [], findById: async (_id: string) => ({ _id, orgId: ORG, metadata }) } as never)
    inChat({})
    expect(await seenBy(OTHER, open)).to.equal('shown')
    expect(await seenBy(OTHER, open, answer(), [], asked)).to.not.equal('shown')
    expect(await seenBy(ASKER, open, answer(), [], asked)).to.equal('shown')
    inChat({ forkedFromConversationId: 'e'.repeat(24), forkedMessageCount: 2 })
    expect(await seenBy(ASKER, open, answer(), [], asked)).to.equal('sources_not_known')
    expect(await seenBy(ASKER, open)).to.equal('shown')
  })

  it('another reader does not, though it is published to them too', async () => {
    expect(await seenBy(OTHER, { published: ['rec-1'] })).to.equal('no_access')
  })

  it('an answer that names nobody is its chat’s owner’s; a copy that names nobody says nothing of whose it was', async () => {
    const nobodys = (over: Record<string, unknown> = {}) => answer({ requestedBy: undefined, ...over })
    expect(await seenBy(ASKER, { published: ['rec-1'] }, nobodys())).to.equal('shown')
    expect(await seenBy(ASKER, {}, nobodys())).to.equal(LOST)
    expect(await seenBy(ASKER, { published: ['rec-1'] }, nobodys({ copied: true }))).to.equal(LOST)
    expect(await seenBy(OTHER, { published: ['rec-1'] }, nobodys())).to.equal('no_access')
  })

  it('one made with code or SQL stays as its label decided: the label names such a call itself', async () => {
    const text = { type: 'text', content: TEXT }
    for (const toolName of ['run_code', 'coding_sandbox__execute_python', 'sql__execute_sql_query', 'codegraph__search_code']) {
      const parts = [{ type: 'tool_call', toolCallId: 't1', toolName, status: 'completed' }, text]
      const row = answer({ parts, sourcesRead: { recordIds: ['rec-1'], complete: false, callsCounted: true } })
      row.provenance = { ...(row.provenance as object), contentHash: labelContentHash(TEXT, parts) }
      expect(await seenBy(OTHER, { open: ['rec-1'] }, row), toolName).to.equal('shown')
      expect(await seenBy(OTHER, {}, row), toolName).to.equal('no_access')
    }
    // A list that is not whole, with no such call.
    expect(await seenBy(OTHER, { open: ['rec-1'] }, answer({ sourcesRead: { recordIds: ['rec-1'], complete: false } }))).to.equal('personal')
  })

  it('for a reader who did not ask, the label and the steps must both allow it, whatever the label', async () => {
    const step = { type: 'tool_call', toolCallId: 't1', toolName: 'mcp_tracker__list', status: 'failed' }
    const parts = [step, { type: 'text', content: TEXT }]
    const base = { parts, sourcesRead: { recordIds: ['rec-1'], complete: false, callsCounted: true } }
    const label = answer().provenance as Record<string, unknown> & { direct: object }
    const contentHash = labelContentHash(TEXT, parts)
    const cases: Record<string, unknown> = {
      'of other steps': label,
      'short of a part': { ...label, contentHash, complete: false },
      'with a reason it is short': { ...label, contentHash, incomplete: ['untagged_part:tool'] },
      'of a version this build does not read': { ...label, contentHash, v: 99 },
      'with a kind of source this build does not read': { ...label, contentHash, direct: { ...label.direct, later: ['x'] } },
      'that cannot be read': 'x',
      'that is not there': undefined,
      // One that names the asker.
      'that names the asker': { ...label, contentHash, direct: { ...label.direct, personal: [ASKER] } },
    }
    for (const [name, provenance] of Object.entries(cases))
      expect(await seenBy(OTHER, { open: ['rec-1'] }, answer({ ...base, provenance })), name).to.not.equal('shown')
    expect(await seenBy(ASKER, { open: ['rec-1'] }, answer({ ...base, provenance: cases['that names the asker'] }))).to.equal('shown')
  })

  describe('an answer whose label allows it and whose steps do not', () => {
    const text = { type: 'text', content: TEXT }
    const CODE = { type: 'tool_call', toolCallId: 't2', toolName: 'run_code', status: 'completed' }
    const live = (toolName: string, status = 'completed') => ({ type: 'tool_call', toolCallId: 't1', toolName, status })
    /** The answer with these steps, its label bound to them. */
    const made = (parts: object[], over: Record<string, unknown> = {}, label: Record<string, unknown> = {}) => {
      const row = answer({ parts: [...parts, text], ...over })
      row.provenance = { ...(row.provenance as object), contentHash: labelContentHash(TEXT, [...parts, text]), ...label }
      return row
    }
    const direct = (over: object) => ({ direct: { ...(answer().provenance as { direct: object }).direct, ...over } })
    const SHORT = { sourcesRead: { recordIds: ['rec-1'], complete: false, callsCounted: true } }
    const open = { open: ['rec-1'] }

    it('is read by its asker alone, whether the call answered or failed, new or stored earlier', async () => {
      const cases: Record<string, ReturnType<typeof answer>> = {
        'an MCP server’s call': made([live('mcp_tracker__list')], SHORT),
        'a connector’s call that failed': made([live('jira__search_issues', 'failed')], SHORT),
        'stored earlier': made([live('jira__search_issues')]),
        'stored with no list': made([live('jira__search_issues')], { sourcesRead: undefined }),
        'in a sub-agent': made([{ type: 'sub_agent', runId: 'run-2', parts: [live('mcp_tracker__list')] }]),
        'beside code': made([CODE, live('mcp_tracker__list')], SHORT),
        'in a run whose steps are not here': made([{ type: 'sub_agent', runId: 'run-2' }, CODE], SHORT),
        'with no step to show for it': made([], SHORT),
        'a live item': made([], { sourcesRead: { recordIds: ['rec-1', 'live:1'], complete: true, callsCounted: true } }),
      }
      for (const [name, row] of Object.entries(cases)) {
        expect(await seenBy(OTHER, open, row), name).to.equal('personal')
        expect(await seenBy(ASKER, open, row), name).to.equal('shown')
      }
      // A call that never went out read nothing.
      expect(await seenBy(OTHER, open, made([live('jira__create_issue', 'blocked')]))).to.equal('shown')
    })

    it('hides the later answers built on it from everybody but their asker', async () => {
      const first = made([live('jira__search_issues')])
      const later = {
        ...answer({ _id: '00000000000000000000000b', seq: 4 }),
        provenance: { ...(answer().provenance as object), parents: [{ id: String(first._id), ver: VER, mode: 'full' }] },
      }
      for (const [parent, shown] of [[first, 'no_access'], [answer(), 'shown']] as const) {
        expect(await seenBy(OTHER, open, later, [parent])).to.equal(shown)
        expect(await seenBy(ASKER, open, later, [parent])).to.equal('shown')
      }
    })

    it('a service agent’s call on its own sign-in goes to who can use the agent, only where the label says so for certain', async () => {
      const agent = direct({ agents: [{ key: 'agent-1', kind: 'service' }] })
      const calls = [live('jira__search_issues')]
      const uses = { ...open, agents: true }
      expect(await seenBy(OTHER, uses, made(calls, SHORT, { ...agent, tagset: 3 }))).to.equal('shown')
      expect(await seenBy(OTHER, { ...open, agents: false }, made(calls, SHORT, { ...agent, tagset: 3 }))).to.equal('agent')
      // A call that failed is on no list, and no label speaks for it.
      const failed = made([live('jira__search_issues', 'failed')], SHORT, { ...agent, tagset: 3 })
      expect(await seenBy(OTHER, uses, failed)).to.equal('personal')
      expect(await seenBy(ASKER, uses, failed)).to.equal('shown')
      // An older label, or one of no service agent, does not say for certain.
      expect(await seenBy(OTHER, uses, made(calls, SHORT, { ...agent, tagset: 2 }))).to.equal('personal')
      expect(await seenBy(OTHER, uses, made(calls, SHORT, { tagset: 3 }))).to.equal('personal')
      // The asker's own call in the same run is named by the label.
      const both = direct({ agents: [{ key: 'agent-1', kind: 'service' }], personal: [ASKER] })
      expect(await seenBy(OTHER, uses, made(calls, SHORT, { ...both, tagset: 3 }))).to.equal('personal')
    })
  })

  it('while it cannot be read whether it is published, it is unconfirmed for its asker, and closed to anyone else', async () => {
    expect(await seenBy(ASKER, { publishedUnread: ['rec-1'] })).to.equal(UNCONFIRMED)
    expect(await seenBy(OTHER, { publishedUnread: ['rec-1'] })).to.equal('no_access')
  })
})
