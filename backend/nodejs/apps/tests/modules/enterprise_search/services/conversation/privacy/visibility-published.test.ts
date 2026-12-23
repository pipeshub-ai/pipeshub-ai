import { expect } from 'chai'
import {
  resetVisibility,
  visibleRows,
  type Reader,
  type ReaderRow,
  type ReaderSession,
  type VisibilityDeps,
} from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { VerdictStore } from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/verdict-store'
import { labelContentHash } from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/label'

/** Where answers go by their labels, a record published to a reader counts for the answers that name them as asker. */

const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const ROOM = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const ASKER = 'd00000000000000000000001'
const OTHER = 'c00000000000000000000002'
const T0 = new Date('2026-10-01T10:00:00Z')
const T1 = new Date('2026-10-02T10:00:00Z')
const VER = '00000000000000000000000f'
const session: ReaderSession = { _id: ROOM, orgId: ORG, userId: ASKER, sharedWith: [{ userId: OTHER, accessLevel: 'write', addedAt: T0 }] }

const answer = (over: Record<string, unknown> = {}): ReaderRow & Record<string, unknown> => {
  const parts = [{ type: 'text', content: 'It says hello.' }]
  return {
    _id: '00000000000000000000000a',
    sessionId: ROOM,
    orgId: ORG,
    messageType: 'bot_response',
    requestedBy: ASKER,
    content: 'It says hello.',
    parts,
    labelVer: VER,
    provenance: {
      v: 5, ver: VER, contentHash: labelContentHash('It says hello.', parts), parents: [], complete: true, tagset: 1, pub: true,
      direct: { records: ['rec-1'], vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] },
    },
    createdAt: T1,
    ...over,
  }
}

const verdictFor = async (userId: string, said: { published?: string[]; publishedUnread?: string[] }, row = answer()) => {
  const deps: Partial<VisibilityDeps> = {
    readable: async (_who, ids) => ({
      readable: new Set(),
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
  return (await visibleRows(reader, session, [row], { deps, member: true })).get(String(row._id))?.verdict
}

describe('a labelled answer made from a published record', () => {
  afterEach(() => resetVisibility())

  it('its asker reads it while the record is published to them, and not after', async () => {
    expect(await verdictFor(ASKER, { published: ['rec-1'] })).to.equal('visible')
    expect(await verdictFor(ASKER, {})).to.equal('hidden')
  })

  it('another reader does not, though it is published to them too', async () => {
    expect(await verdictFor(OTHER, { published: ['rec-1'] })).to.equal('hidden')
  })

  it('nor does the chat’s owner where the answer names nobody', async () => {
    expect(await verdictFor(ASKER, { published: ['rec-1'] }, answer({ requestedBy: undefined }))).to.equal('hidden')
  })

  it('while it cannot be read whether it is published, it is unchecked for its asker alone', async () => {
    expect(await verdictFor(ASKER, { publishedUnread: ['rec-1'] })).to.equal('unchecked')
    expect(await verdictFor(OTHER, { publishedUnread: ['rec-1'] })).to.equal('hidden')
  })
})
