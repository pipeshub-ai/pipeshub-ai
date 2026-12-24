/**
 * Random chats for the closure property tests: rows of every kind the reader check judges, with labels that name
 * records, containers, people, agents, uploads, projects and marks, earlier answers in every mode, files by the run
 * that wrote them, versions archived by a regenerate or a removal, shares of current and archived versions, answers
 * from before labels, copies and questions (some removed), and labels that cannot be relied on. Agents answer (some on a
 * service account by their record, some whose record can't be read; some with skills not everyone opens, which an older
 * label says nothing of), in a thread of their own too; shares stay with
 * agents and count on earlier shares and copies; a copy says what it was made from, and one taken out what took its place.
 * Every parent is an earlier version, as the AI backend names them; a world is the same for a seed.
 */
import { archivedLabelHistory, labelContentHash } from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/label'
import type { Reader, ReaderRow, ReaderSession, VisibilityDeps } from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { isStoredClosure } from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/closure'
import { VerdictStore } from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/verdict-store'

export const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa'
export const ROOM = 'bbbbbbbbbbbbbbbbbbbbbbbb'
export const THREAD = 'dddddddddddddddddddddddd'
export const OTHER = 'eeeeeeeeeeeeeeeeeeeeeeee'
/** An agent's thread of the room. */
export const AGENT_THREAD = 'abababababababababababab'

export const DANA = 'd00000000000000000000001'
export const CAROL = 'c00000000000000000000002'
export const BOB = 'b00000000000000000000003'
export const IVY = 'e00000000000000000000004'
export const PRIYA = 'f00000000000000000000005'
export const ZED = '900000000000000000000006'
export const PEOPLE = [DANA, CAROL, BOB, IVY, PRIYA, ZED]

export const T0 = new Date('2026-10-01T10:00:00Z')
export const T1 = new Date('2026-10-02T10:00:00Z')
export const T2 = new Date('2026-10-03T10:00:00Z')

const RECORDS = ['rec-a', 'rec-b', 'rec-c', 'rec-d', 'rec-e']
const NODES = ['kb-1', 'kb-2']
const AGENTS = ['agent-open', 'agent-closed', 'agent-unknown']
/** Who can't open a skill each agent has now; of `agent-lost`'s nothing can be said, and one left out has none. */
const CLOSED_SKILLS: Record<string, string[] | undefined> = { 'agent-open': [CAROL, IVY], 'agent-closed': [DANA, BOB], 'agent-lost': undefined }
/** Who owns each agent: some own it, some don't; of `agent-lost` nothing can be said. */
const AGENT_OWNERS: Record<string, string[] | undefined> = { 'agent-open': [DANA, CAROL], 'agent-closed': [BOB], 'agent-lost': undefined }
/** What each agent's own record says of a service account: some run on one, whatever their labels say; some can't be read. */
const SERVICE_RECORDS: Record<string, boolean | undefined> = { 'agent-open': false, 'agent-closed': false, 'agent-service': true, 'agent-lost': undefined }
const PROJECTS = ['proj-open', 'proj-closed', 'proj-unknown', 'proj-deleted']
const DIRECT_KEYS = ['records', 'vrids', 'nodes', 'saVrids', 'personal', 'agents', 'chat', 'projects', 'marks']

/** A small seeded generator (mulberry32): the same world for the same seed. */
export class Rng {
  private state: number
  constructor(seed: number) {
    this.state = seed >>> 0
  }
  next(): number {
    this.state = (this.state + 0x6d2b79f5) >>> 0
    let t = this.state
    t = Math.imul(t ^ (t >>> 15), t | 1)
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61)
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
  chance(p: number): boolean {
    return this.next() < p
  }
  int(n: number): number {
    return Math.floor(this.next() * n)
  }
  pick<T>(items: readonly T[]): T {
    return items[this.int(items.length)] as T
  }
  some<T>(items: readonly T[], p: number): T[] {
    return items.filter(() => this.chance(p))
  }
}

export type Row = ReaderRow & Record<string, unknown>

export interface World {
  rows: Row[]
  store: Map<string, Row>
  sessions: Map<string, ReaderSession>
  /** The session a share of a row of each chat is read in: a thread's has its room's people. */
  shareSessions: Map<string, ReaderSession>
  opens: Map<string, Set<string>>
  deleted: Set<string>
  agents: Map<string, Set<string> | undefined>
  chatsRead: Map<string, Map<string, boolean | undefined>>
  projectsRead: Map<string, Map<string, boolean | 'deleted' | undefined>>
  /** The access check fails for these readers. */
  failing: Set<string>
  switchAt: number | undefined | 'fails'
  /** Each row as it was after each write of it (`write`: a version written) or other change, in the order they happened. */
  timeline: Array<{ kind: 'write' | 'change'; row: Row }>
}

let counter = 0
/** Ids that sort and read as ObjectIds, made in time order. */
const nextId = (at: Date): string => {
  counter += 1
  const seconds = Math.floor(at.getTime() / 1000) + counter
  return `${seconds.toString(16).padStart(8, '0')}${counter.toString(16).padStart(16, '0')}`
}

/** A card's expiry: long past, or far ahead of any clock the check reads. */
const EXPIRED = Date.UTC(2020, 0, 1)
const NOT_EXPIRED = Date.UTC(2100, 0, 1)
/** What a reply to a card in the same turn says, and a question of a person's own that only opens like one. */
const REPLIES = ['Tool approval: allow', 'Tool approval: deny', 'User selections:\n1. "Which?" → Yes', 'Tool approval: who signs off on the Q3 plan?']

const emptyDirect = (): Record<string, unknown[]> => Object.fromEntries(DIRECT_KEYS.map((k) => [k, []]))

/** An earlier version a label may name: a row and one of its versions, real or not. */
interface Named {
  row: Row
  vers: string[]
}

export function makeWorld(seed: number): World {
  counter = 0
  const rng = new Rng(seed)
  // Agents, shares that ask more, and what copies were made from: drawn apart, so the rest of a seed's world stays as it was.
  const extra = new Rng(seed * 6700417)
  // Labels from before they said whether a run was given skill text its asker can't open, drawn apart too.
  const older = new Rng(seed * 15485863)
  // Approval cards and the replies to them, drawn apart too.
  const cards = new Rng(seed * 2147483647)
  const room: ReaderSession = {
    _id: ROOM,
    orgId: ORG,
    userId: DANA,
    sharedWith: [
      { userId: CAROL, accessLevel: 'write', addedAt: T0 },
      { userId: BOB, accessLevel: 'write', addedAt: T0 },
      { userId: IVY, accessLevel: 'read', addedAt: rng.chance(0.5) ? T0 : T2 },
      { userId: PRIYA, accessLevel: 'write', addedAt: T2 },
    ],
    ...(rng.chance(0.25) && { privacyStampedAt: new Date('2026-10-02T12:00:00Z') }),
  }
  const thread: ReaderSession = { _id: THREAD, orgId: ORG, userId: CAROL, parentId: ROOM }
  const other: ReaderSession = { _id: OTHER, orgId: ORG, userId: BOB, sharedWith: [{ userId: DANA, accessLevel: 'write', addedAt: T0 }] }
  // The room's agent thread, as it is read: the room's people, its own id, its room's id, its agent.
  const threadAgent = extra.pick(['agent-open', 'agent-open', 'agent-closed', 'agent-unknown', 'agent-service'])
  const agentThread: ReaderSession = { ...room, _id: AGENT_THREAD, agentRoomId: ROOM, agentKey: threadAgent }
  const sessions = new Map<string, ReaderSession>([
    [ROOM, room],
    [THREAD, thread],
    [OTHER, other],
    [AGENT_THREAD, agentThread],
  ])
  const shareSessions = new Map<string, ReaderSession>([
    [ROOM, extra.chance(0.1) ? { ...room, agentKey: extra.pick(['agent-open', 'agent-service', 'agent-lost']) } : room],
    [THREAD, { ...room, _id: THREAD, parentId: ROOM }],
    [OTHER, other],
    [AGENT_THREAD, agentThread],
  ])
  // An agent's thread that does not say which agent's, and a chat that is nobody's.
  if (older.chance(0.04)) shareSessions.set(ROOM, { ...room, agentKey: '' })
  if (older.chance(0.04)) shareSessions.set(AGENT_THREAD, { ...agentThread, agentKey: '' })
  const opens = new Map<string, Set<string>>()
  for (const who of PEOPLE) opens.set(who, new Set(rng.some([...RECORDS, ...NODES], 0.75)))
  opens.set(DANA, new Set(rng.some([...RECORDS, ...NODES], 0.9)))
  const deleted = new Set(rng.some(RECORDS, 0.12))
  const agents = new Map<string, Set<string> | undefined>([
    ['agent-open', new Set(PEOPLE)],
    ['agent-closed', new Set(rng.some(PEOPLE, 0.4))],
    ['agent-unknown', undefined],
    ['agent-service', new Set(PEOPLE)],
    ['agent-lost', new Set(PEOPLE)],
  ])
  const chatsRead = new Map<string, Map<string, boolean | undefined>>()
  const projectsRead = new Map<string, Map<string, boolean | 'deleted' | undefined>>()
  for (const who of PEOPLE) {
    chatsRead.set(who, new Map([[OTHER, rng.chance(0.5)], [ROOM, rng.chance(0.7) ? true : undefined]]))
    projectsRead.set(
      who,
      new Map<string, boolean | 'deleted' | undefined>([
        ['proj-open', true],
        ['proj-closed', rng.chance(0.3)],
        ['proj-unknown', undefined],
        // Deleted for everyone who asks: only the askers of answers that named it keep them.
        ['proj-deleted', 'deleted'],
      ]),
    )
  }
  const failing = new Set(rng.chance(0.15) ? [rng.pick(PEOPLE)] : [])
  const switchAt = rng.chance(0.1) ? undefined : rng.chance(0.05) ? 'fails' : T1.getTime()

  const rows: Row[] = []
  const named: Named[] = []
  const runs: string[] = []
  const timeline: World['timeline'] = []
  const record = (kind: 'write' | 'change', row: Row): void => {
    timeline.push({ kind, row: structuredClone(row) })
  }
  let seq = 0
  let clock = T0.getTime()
  const tick = (): Date => {
    clock += 60_000
    return new Date(clock)
  }
  const chatOf = (): string => {
    const chat = rng.chance(0.8) ? ROOM : rng.chance(0.6) ? THREAD : OTHER
    return extra.chance(0.2) ? AGENT_THREAD : chat
  }
  /**
   * What a share of a version made at `before` asks beside its consent, sometimes: agents it stays with, and earlier
   * versions it counts on (a version counts on what its run was given, so only on earlier ones).
   */
  const asksMore = (before: string, inChat?: string): Record<string, unknown> => {
    const out: Record<string, unknown> = {}
    if (extra.chance(0.15)) out.agents = extra.chance(0.95) ? [extra.pick(AGENTS)] : 'agent-open'
    const earlier = named.filter((n) => inChat === undefined || n.row.sessionId === inChat).flatMap((n) =>
      n.row.messageType === 'shared_answer'
        ? String(n.row._id) < before ? [{ row: String(n.row._id), ver: '' }] : []
        : n.vers.filter((ver) => (ver === 'legacy' ? String(n.row._id) : ver) < before).map((ver) => ({ row: String(n.row._id), ver })),
    )
    if (extra.chance(inChat === undefined ? 0.3 : 0.8) && earlier.length > 0) {
      out.on = extra.chance(0.97) ? Array.from({ length: 1 + extra.int(2) }, () => extra.pick(earlier)) : [{ row: 7 }]
    }
    return out
  }
  /** What a copy was made from: an answer of any chat at one of its versions, or nothing it can be read from. */
  const copiedFromSome = (sharedBy: string): Record<string, unknown> => {
    const base = { sharedBy, sharedAt: new Date(clock) }
    const originals = named.filter((n) => n.row.messageType === 'bot_response')
    if (originals.length === 0 || extra.chance(0.08)) return base
    const original = extra.pick(originals)
    const ver = extra.pick(original.vers)
    // The message of an agent thread's answer counts on shares of that thread more often than not.
    const inThread = original.row.sessionId === AGENT_THREAD && extra.chance(0.7) ? AGENT_THREAD : undefined
    const { on } = asksMore(ver === 'legacy' ? String(original.row._id) : ver, inThread)
    return {
      ...base,
      sessionId: original.row.sessionId,
      messageId: original.row._id,
      ...(original.row.sessionId === AGENT_THREAD && extra.chance(0.9) && { fromAgentThread: true }),
      ...(extra.chance(0.9) && { ver }),
      ...(on !== undefined && { on }),
    }
  }
  const askerOf = (chat: string): string =>
    chat === THREAD ? (rng.chance(0.8) ? CAROL : DANA) : chat === OTHER ? rng.pick([BOB, DANA]) : rng.pick([DANA, CAROL, BOB, IVY, PRIYA])

  /** Takes a copy out of its chat as a removal does: what it was made from is kept apart, or lost on an old one. */
  const takeOut = (copy: Row, at: Date): void => {
    const from = copy.sharedFrom as Record<string, unknown>
    copy.removedAt = at
    copy.sharedFrom = { sharedBy: from.sharedBy, sharedAt: from.sharedAt }
    if (from.messageId !== undefined && extra.chance(0.85)) copy.removedFrom = { sessionId: from.sessionId, messageId: from.messageId, ver: from.ver }
    record('change', copy)
  }

  const parentsFor = (): unknown[] => {
    const out: unknown[] = []
    const count = rng.int(4)
    for (let i = 0; i < count && named.length > 0; i += 1) {
      const target = rng.pick(named)
      const ver = rng.chance(0.08) ? `gone-${rng.int(1000)}` : rng.pick(target.vers)
      const kind = target.row.messageType
      const mode =
        kind === 'bot_response' || kind === 'error'
          ? rng.chance(0.55)
            ? 'text'
            : rng.chance(0.8)
              ? 'full'
              : rng.pick(['grant', 'preswitch'])
          : rng.chance(0.85)
            ? 'text'
            : 'full'
      out.push({ id: String(target.row._id), ver, mode })
    }
    if (rng.chance(0.05)) out.push({ id: nextId(T0), ver: nextId(T0), mode: 'text' })
    if (runs.length > 0 && rng.chance(0.15)) {
      const runId = rng.chance(0.85) ? rng.pick(runs) : 'run-nobody'
      // With no run: a file saved before the rules, whose record names its chat and when the version read was written,
      // or one whose record could not be read.
      const before = rng.chance(0.6) && { conversationId: rng.pick([ROOM, OTHER, THREAD]), writtenAt: (rng.chance(0.7) ? T0 : T2).getTime() }
      out.push({ id: '', ver: '', mode: 'full', artifactId: `art-${rng.int(3)}`, ...(rng.chance(0.9) ? { runId } : before) })
    }
    if (rng.chance(0.03)) out.push('not a parent')
    return out
  }

  const labelFor = (asker: string, chat: string, ver: string, content: string, parts: unknown[]): Record<string, unknown> => {
    const direct = emptyDirect()
    direct.records = rng.some(RECORDS, 0.25)
    direct.nodes = rng.some(NODES, 0.12)
    if (rng.chance(0.12)) direct.personal = [rng.chance(0.7) ? asker : rng.pick(PEOPLE)]
    if (rng.chance(0.12)) direct.agents = [{ key: rng.pick(AGENTS), kind: 'config' }]
    if (rng.chance(0.1)) direct.chat = [{ conversationId: rng.pick([chat, OTHER, ROOM, '']), recordId: 'up-1' }]
    if (rng.chance(0.08)) direct.projects = [rng.pick(PROJECTS)]
    if (rng.chance(0.06)) direct.marks = [{ source: 'searx', ver: 1 }]
    if (extra.chance(0.08)) direct.agents = [{ key: 'agent-open', kind: 'config' }, ...(extra.chance(0.6) ? [{ key: extra.pick(['agent-open', 'agent-open', 'agent-closed', 'agent-lost']), kind: 'config', skill: true }] : [])]
    if (extra.chance(0.015)) direct.agents = [{ key: 'agent-service', kind: extra.chance(0.5) ? 'service' : 'config' }]
    if (extra.chance(0.015)) direct.saVrids = extra.chance(0.6) ? ['shared-sign-in:srv'] : ['vr-1', 'shared-sign-in:srv']
    const complete = !rng.chance(0.08)
    const label: Record<string, unknown> = {
      v: rng.chance(0.03) ? 6 : 5,
      ver,
      contentHash: labelContentHash(content, parts),
      direct,
      parents: parentsFor(),
      complete,
      tagset: older.chance(0.3) ? older.int(2) : 2,
      pub: rng.chance(0.35),
      ...(!complete && { incomplete: ['untagged_prompt_part:tool'] }),
    }
    if (rng.chance(0.02)) (label.direct as Record<string, unknown>).future = []
    return label
  }

  const turns = 4 + rng.int(18)
  for (let t = 0; t < turns; t += 1) {
    const at = tick()
    const chat = chatOf()
    const asker = askerOf(chat)
    const roll = rng.next()
    if (roll < 0.15) {
      const q: Row = { _id: nextId(at), sessionId: chat, orgId: ORG, seq: ++seq, messageType: rng.chance(0.85) ? 'user_query' : 'note', authorUserId: asker, content: `Q${t}`, createdAt: at }
      // Some are a reply to a card in the same turn, which opens no turn of its own (`startsTurn`).
      if (q.messageType === 'user_query' && cards.chance(0.2)) q.content = cards.pick(REPLIES)
      rows.push(q)
      record('change', q)
      if (rng.chance(0.15)) {
        q.removedAt = tick()
        record('change', q)
      }
      named.push({ row: q, vers: ['legacy'] })
      continue
    }
    if (roll < 0.25) {
      // An answer from before labels; some were labelled since.
      const old: Row = {
        _id: nextId(at),
        sessionId: chat,
        orgId: ORG,
        seq: ++seq,
        messageType: 'bot_response',
        requestedBy: rng.chance(0.9) ? asker : undefined,
        content: `Old ${t}`,
        referenceData: rng.some(RECORDS, 0.3).map((id) => ({ id, recordId: id })),
        createdAt: rng.chance(0.8) ? T0 : at,
      }
      if (rng.chance(0.15)) {
        old.labelVer = nextId(at)
        old.labelHistory = [{ ver: 'legacy' }]
      }
      rows.push(old)
      record('change', old)
      named.push({ row: old, vers: ['legacy'] })
      continue
    }
    if (roll < 0.32 && named.length > 0) {
      const copy: Row = { _id: nextId(at), sessionId: chat, orgId: ORG, seq: ++seq, messageType: 'shared_answer', authorUserId: asker, requestedBy: asker, content: `Copy ${t}`, createdAt: at, sharedFrom: copiedFromSome(asker) }
      rows.push(copy)
      record('change', copy)
      if (rng.chance(0.2)) takeOut(copy, tick())
      named.push({ row: copy, vers: ['legacy'] })
      continue
    }
    if (roll < 0.36) {
      const card: Row = { _id: nextId(at), sessionId: chat, orgId: ORG, seq: ++seq, messageType: 'tool_call', requestedBy: asker, content: 'card', createdAt: at }
      rows.push(card)
      record('change', card)
      continue
    }
    const labelVer = nextId(at)
    const content = `Answer ${t}`
    // A call that waits on its asker's card, now and then: its own or a sub-agent's, answered or not, expired or not.
    const holds = cards.chance(0.25)
    const call = {
      type: 'tool_call',
      toolCallId: `call-${t}`,
      toolName: 'tracker__create_issue',
      status: 'awaiting_approval',
      approval: { approvalId: `appr-${t}`, serverName: 'Tracker', toolName: 'create_issue', kind: 'write', expiresAt: cards.chance(0.15) ? EXPIRED : NOT_EXPIRED, arguments: { summary: 's' } },
    }
    const parts: Array<Record<string, unknown>> = !holds
      ? [{ type: 'text', content }]
      : cards.chance(0.35)
        ? [{ type: 'text', content }, { type: 'tool_call', toolCallId: `sub-${t}`, toolName: 'agent__ask', status: 'success', parts: [call] }]
        : [{ type: 'text', content }, call]
    const runId = `run-${t}`
    runs.push(runId)
    const row: Row = {
      _id: nextId(at),
      sessionId: chat,
      orgId: ORG,
      seq: ++seq,
      messageType: rng.chance(0.9) ? 'bot_response' : 'error',
      requestedBy: rng.chance(0.95) ? asker : undefined,
      content,
      parts,
      labelVer,
      runId,
      createdAt: at,
    }
    if (holds && cards.chance(0.3)) row.approvalAnswered = { decision: cards.pick(['approved', 'denied']), ran: cards.chance(0.5) }
    if (!rng.chance(0.05)) row.provenance = labelFor(asker, chat, labelVer, content, parts)
    if (extra.chance(0.06)) row.respondingAgentKey = extra.pick(['agent-open', 'agent-open', ...AGENTS, 'agent-service', 'agent-lost'])
    rows.push(row)
    record('write', row)
    named.push({ row, vers: [labelVer] })
    // Its card as a row that names no run, sometimes after a reply in the same turn.
    if (holds && cards.chance(0.4)) {
      if (cards.chance(0.4)) {
        const reply: Row = { _id: nextId(at), sessionId: chat, orgId: ORG, seq: ++seq, messageType: 'user_query', authorUserId: asker, content: cards.pick(REPLIES), createdAt: at }
        rows.push(reply)
        record('change', reply)
      }
      const card: Row = { _id: nextId(at), sessionId: chat, orgId: ORG, seq: ++seq, messageType: 'tool_call', requestedBy: asker, content: 'card', createdAt: at }
      rows.push(card)
      record('change', card)
    }
    // Shared at once, sometimes: later answers are made knowing it.
    if (rng.chance(0.08)) {
      row.consent = { by: row.requestedBy ?? DANA, at: new Date(clock), ver: labelVer, scope: 'everyone', ...asksMore(labelVer) }
      record('change', row)
    }
  }

  // Later writes: regenerates and removals archive a version; shares of current and archived versions.
  const answers = rows.filter((r) => (r.messageType === 'bot_response' || r.messageType === 'error') && typeof r.labelVer === 'string')
  for (const row of answers) {
    const versions = named.find((n) => n.row === row) as Named
    const rewrites = rng.chance(0.25) ? 1 + rng.int(3) : 0
    for (let i = 0; i < rewrites; i += 1) {
      const at = tick()
      const retire = rng.chance(0.2)
      const history = archivedLabelHistory(row, retire ? at : undefined) ?? []
      row.labelHistory = history
      const labelVer = nextId(at)
      row.labelVer = labelVer
      delete row.consent
      delete row.consentTo
      if (retire) {
        row.removedAt = at
        row.content = ''
        row.parts = []
        delete row.provenance
        versions.vers.push(labelVer)
        record('write', row)
        break
      }
      const content = `Answer again ${i}`
      const parts = [{ type: 'text', content }]
      row.content = content
      row.parts = parts
      const runId = `${String(row.runId)}-again-${i}`
      row.runId = runId
      runs.push(runId)
      row.provenance = labelFor(typeof row.requestedBy === 'string' ? row.requestedBy : DANA, String(row.sessionId), labelVer, content, parts)
      versions.vers.push(labelVer)
      record('write', row)
    }
    if (rng.chance(0.08) && typeof row.content === 'string') {
      row.content = `${row.content} (changed behind its label)`
      record('change', row)
    }
  }
  for (const row of answers) {
    if (!rng.chance(0.25)) continue
    const vers = (named.find((n) => n.row === row) as Named).vers
    const ver = rng.pick(vers)
    const scope = rng.chance(0.6) ? 'everyone' : 'people'
    const consent = { by: row.requestedBy ?? DANA, at: T2, ver, scope, ...asksMore(ver) }
    const people = rng.some([CAROL, BOB, IVY, PRIYA], 0.5)
    const consentTo = people.map((userId) => ({ userId, memberSince: rng.chance(0.85) ? `direct:${T0.toISOString()}` : 'owner' }))
    if (ver === row.labelVer) {
      row.consent = consent
      if (scope === 'people') row.consentTo = consentTo
    } else if (Array.isArray(row.labelHistory)) {
      const entry = (row.labelHistory as Array<Record<string, unknown>>).find((e) => e.ver === ver)
      if (entry) {
        entry.consent = consent
        if (scope === 'people') entry.consentTo = consentTo
      }
    }
    record('change', row)
  }
  for (const n of named) {
    if (n.row.messageType === 'bot_response' && n.row.labelVer === undefined && rng.chance(0.2)) {
      n.row.consent = { by: DANA, at: T2, ver: 'legacy', scope: 'everyone', how: 'earlier' }
      record('change', n.row)
    }
  }
  // Some shares are stopped again.
  for (const row of answers) {
    if (row.consent !== undefined && rng.chance(0.2)) {
      delete row.consent
      delete row.consentTo
      record('change', row)
    }
  }
  // Some copies taken out are shared again, at their version or a newer one; some of those are taken out in turn, and
  // some name a copy that does not stand for them.
  for (const copy of rows.filter((r) => r.messageType === 'shared_answer' && r.removedAt !== undefined)) {
    if (!extra.chance(0.6)) continue
    const at = tick()
    const from = copy.removedFrom as Record<string, unknown> | undefined
    const same = from !== undefined && extra.chance(0.9)
    const original = same ? named.find((n) => n.row._id === from.messageId) : undefined
    const again: Row = {
      _id: nextId(at),
      sessionId: extra.chance(0.95) ? copy.sessionId : OTHER,
      orgId: ORG,
      seq: ++seq,
      messageType: 'shared_answer',
      authorUserId: copy.authorUserId,
      requestedBy: copy.requestedBy,
      content: 'Copy again',
      createdAt: at,
      sharedFrom: same
        ? { sharedBy: copy.authorUserId, sharedAt: at, sessionId: from.sessionId, messageId: from.messageId, ...(from.sessionId === AGENT_THREAD && { fromAgentThread: true }), ver: original && extra.chance(0.3) ? extra.pick(original.vers) : from.ver, ...(extra.chance(0.3) && { on: asksMore(String(from.messageId)).on }) }
        : copiedFromSome(String(copy.authorUserId)),
    }
    rows.push(again)
    record('change', again)
    copy.again = again._id
    record('change', copy)
    if (extra.chance(0.3)) {
      takeOut(again, tick())
      if (extra.chance(0.3)) {
        again.again = copy._id
        record('change', again)
      }
    }
  }
  const store = new Map(rows.map((r) => [String(r._id), r]))
  return { rows, store, sessions, shareSessions, opens, deleted, agents, chatsRead, projectsRead, failing, switchAt, timeline }
}

/** The shares of a store's rows, as the repository's `listShareMarks` reads them. */
export function shareMarksOf(store: ReadonlyMap<string, Row>, sessionIds: readonly string[]): Array<Record<string, unknown>> {
  const out: Array<Record<string, unknown>> = []
  for (const row of store.values()) {
    if (!sessionIds.includes(String(row.sessionId))) continue
    const history = Array.isArray(row.labelHistory) ? (row.labelHistory as Array<Record<string, unknown>>) : []
    const shared = (row.consent !== null && typeof row.consent === 'object') || history.some((e) => e.consent !== null && typeof e.consent === 'object')
    if (!shared) continue
    out.push({
      _id: String(row._id),
      sessionId: String(row.sessionId),
      ...(typeof row.labelVer === 'string' && { labelVer: row.labelVer }),
      ...(row.consent !== undefined && { consent: row.consent }),
      labelHistory: history.map((e) => ({ ver: e.ver, ...(e.consent !== undefined && { consent: e.consent }) })),
    })
  }
  return out
}

/** Closures kept in memory, as the repository keeps them: by key, each replaced whole; and the shares of the rows. */
export function memoryClosureStore(store: ReadonlyMap<string, Row>) {
  const docs = new Map<string, Record<string, unknown>>()
  const counts = { gets: 0, puts: 0, shares: 0, kept: 0 }
  return {
    docs,
    counts,
    get: async (_org: string, keys: readonly string[]) => {
      counts.gets += 1
      // As `repositoryClosureStore`: a closure another build stored is not one.
      return new Map(keys.flatMap((k) => (isStoredClosure(docs.get(k)) ? [[k, structuredClone(docs.get(k))] as const] : []))) as never
    },
    put: async (_org: string, closures: readonly unknown[]) => {
      counts.puts += 1
      for (const c of closures) {
        counts.kept += 1
        docs.set((c as { _id: string })._id, structuredClone(c as Record<string, unknown>))
      }
    },
    shares: async (_org: string, sessionIds: readonly string[]) => {
      counts.shares += 1
      return shareMarksOf(store, sessionIds) as never
    },
  }
}

/** The reader check's dependencies over a world: the same answers whichever check asks. */
export function depsOf(world: World): Partial<VisibilityDeps> {
  const { store } = world
  return {
    readable: async (who, ids) => {
      if (world.failing.has(who.userId)) {
        return { readable: new Set(), asked: new Set(), deleted: new Set(), failed: true, validUntil: Date.now() + 5_000 }
      }
      const opens = world.opens.get(who.userId) ?? new Set<string>()
      return {
        readable: new Set(ids.filter((id) => opens.has(id) && !world.deleted.has(id))),
        asked: new Set(ids),
        deleted: new Set(ids.filter((id) => world.deleted.has(id))),
        failed: false,
        validUntil: Date.now() + 30_000,
      }
    },
    labels: async (org, ids) =>
      new Map(ids.flatMap((id) => {
        const row = store.get(id)
        return row && org === ORG ? [[id, row] as const] : []
      })),
    runs: async (_org, sessionIds, runIds) =>
      [...store.values()].filter(
        (row) =>
          sessionIds.includes(String(row.sessionId)) &&
          (runIds.includes(row.runId as string) ||
            (Array.isArray(row.labelHistory) &&
              (row.labelHistory as Array<{ runId?: string }>).some((e) => runIds.includes(e.runId as string)))),
      ),
    canUseAgent: async (who, key) => {
      const users = world.agents.get(key)
      return users === undefined ? undefined : users.has(who.userId)
    },
    canReadConversation: async (who, cid) => world.chatsRead.get(who.userId)?.get(cid),
    canReadProject: async (who, pid) => world.projectsRead.get(who.userId)?.get(pid),
    isServiceAgent: async (_who, key) => (key in SERVICE_RECORDS ? SERVICE_RECORDS[key] : false),
    hasClosedSkill: async (who, key) => (key in CLOSED_SKILLS ? CLOSED_SKILLS[key]?.includes(who.userId) : false),
    ownsAgent: async (who, key) => (key in AGENT_OWNERS ? AGENT_OWNERS[key]?.includes(who.userId) : false),
    sharedText: (text) => text,
    switchAt: async () => {
      if (world.switchAt === 'fails') throw new Error('down')
      return world.switchAt
    },
    labelRule: async () => true,
    store: new VerdictStore(),
    chats: async (_org, ids) => new Map(ids.flatMap((id) => (world.sessions.has(id) ? [[id, world.sessions.get(id) as ReaderSession] as const] : []))),
    rowsUpTo: async (_org, sessionId, seq, limit) =>
      [...store.values()]
        .filter((r) => r.sessionId === sessionId && typeof r.seq === 'number' && r.seq <= seq)
        .sort((a, b) => (b.seq as number) - (a.seq as number))
        .slice(0, limit),
    perRecordView: async (who, rows) => {
      const opens = world.opens.get(who.userId) ?? new Set<string>()
      return rows.map((m) => {
        const named = ((m as { referenceData?: Array<{ recordId?: string }> }).referenceData ?? []).map((r) => r.recordId)
        if (world.failing.has(who.userId) && named.length > 0) {
          return { ...m, answerHidden: { redacted: true, reason: 'access_check_unavailable' } }
        }
        return named.every((id) => id !== undefined && opens.has(id)) ? m : { ...m, answerHidden: { redacted: true, reason: 'no_longer_accessible' } }
      })
    },
  }
}

/** The readers a world is judged for: each person, a member or not, in each chat they may read. */
export function readersOf(world: World, rng: Rng): Array<{ reader: Reader; session: ReaderSession | undefined; member: boolean | undefined }> {
  const out: Array<{ reader: Reader; session: ReaderSession | undefined; member: boolean | undefined }> = []
  const extra = new Rng(world.rows.length * 2654435761 + world.timeline.length)
  for (const userId of PEOPLE) {
    const drawn = rng.chance(0.75) ? ROOM : rng.chance(0.6) ? THREAD : rng.chance(0.5) ? OTHER : undefined
    // The agent's thread is read by some of those drawn for the room: drawn apart, as its rows are.
    const sessionId = drawn === ROOM && extra.chance(0.15) ? AGENT_THREAD : drawn
    const session = sessionId === undefined ? undefined : world.sessions.get(sessionId)
    const member = userId === ZED ? rng.chance(0.3) : rng.chance(0.85) ? true : rng.chance(0.5) ? undefined : false
    out.push({ reader: { userId, orgId: ORG }, session, member })
  }
  return out
}
