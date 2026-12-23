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

/** What the page gives `userId` of the answer: that it is shown, or why not. */
const seenBy = async (userId: string, said: { open?: string[]; published?: string[]; publishedUnread?: string[] }, row = answer()) => {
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
    labels: async (_org, ids) => new Map(ids.includes(String(row._id)) ? [[String(row._id), row]] : []),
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
  const { rows } = await readerView(reader, session, [question, row], { deps, member: true, known })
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
  beforeEach(() => setConversationRepository({ listRedactedRecordIds: async () => [] } as never))
  afterEach(() => {
    setConversationRepository()
    resetVisibility()
  })

  it('its asker reads it while the record is published to them, and not after', async () => {
    expect(await seenBy(ASKER, { published: ['rec-1'] })).to.equal('shown')
    expect(await seenBy(ASKER, {})).to.equal(LOST)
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

  it('one made with code or a tool no list names stays as its label decided: the label names such a call', async () => {
    const text = { type: 'text', content: TEXT }
    for (const toolName of ['coding_sandbox__run_code', 'sql__execute_sql_query']) {
      const parts = [{ type: 'tool_call', toolCallId: 't1', toolName, status: 'completed' }, text]
      const row = answer({ parts, sourcesRead: { recordIds: ['rec-1'], complete: false, callsCounted: true } })
      row.provenance = { ...(row.provenance as object), contentHash: labelContentHash(TEXT, parts) }
      expect(await seenBy(OTHER, { open: ['rec-1'] }, row), toolName).to.equal('shown')
      expect(await seenBy(OTHER, {}, row), toolName).to.equal('no_access')
    }
    // A list that is short for another reason still counts.
    expect(await seenBy(OTHER, { open: ['rec-1'] }, answer({ sourcesRead: { recordIds: ['rec-1'], complete: false } }))).to.equal('sources_not_known')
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

  it('while it cannot be read whether it is published, it is unconfirmed for its asker, and closed to anyone else', async () => {
    expect(await seenBy(ASKER, { publishedUnread: ['rec-1'] })).to.equal(UNCONFIRMED)
    expect(await seenBy(OTHER, { publishedUnread: ['rec-1'] })).to.equal('no_access')
  })
})
