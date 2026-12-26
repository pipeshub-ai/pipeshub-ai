/**
 * Generated worlds for the read path (MEM-05a.1, fresh seeds): the frozen v1 fixture varies age, scope, kind and
 * supersession, but one person, one label shape and no agent or shared conversation. These worlds vary what it does
 * not (owner, label sources incl. incomplete and unreadable, agent rows, a shared conversation, supersession depth
 * 1 to 4) and compare `MemoryService` with an independent reference of who may be given what. Every row carries a
 * word of its own, so a search for it must answer that row exactly when the reference says it is servable.
 */
import { expect } from 'chai';
import { InMemoryMemoryStore } from '../../../src/modules/agent-harness/adapters/in-memory-memory-store';
import { InMemoryRecordReadAccess } from '../../../src/modules/agent-harness/adapters/in-memory-record-access';
import { MemoryService } from '../../../src/modules/agent-harness/application/memory-service';
import { SharedCitationService } from '../../../src/modules/agent-harness/application/shared-citations';
import {
  MAX_RECALLED_MEMORIES,
  MemoryEntry,
  MemoryPolicy,
  memoryPin,
} from '../../../src/modules/agent-harness/domain/memory';
import type { ExecutionStore } from '../../../src/modules/agent-harness/ports/execution-store';
import { Rng, RECALL_ORG } from './support/memory-recall-corpus';

const ME = 'alice';
const HERE = 'ses-now';
const ROWS = 150;

interface GeneratedWorld {
  rows: MemoryEntry[];
  /** Length of each supersession chain the world holds (1: a fact never corrected). */
  depths: number[];
}

/** A word no stop list or stemmer touches, unique per index. */
const wordOf = (i: number): string =>
  `qx${String(i).split('').map((d) => 'abcdefghij'[Number(d)]).join('')}k`;

function generate(seed: number): GeneratedWorld {
  const rng = new Rng(seed, 'worlds');
  const rows: MemoryEntry[] = [];
  const depths: number[] = [];
  const base = (i: number): MemoryEntry => {
    const ownerRoll = rng.next();
    const scopeRoll = rng.next();
    const labelRoll = rng.next();
    const scope = scopeRoll < 0.5 ? 'user' : scopeRoll < 0.8 ? 'session' : 'agent';
    const ownerId = ownerRoll < 0.6 ? ME : ownerRoll < 0.9 ? 'bob' : 'carol';
    const label =
      labelRoll < 0.65
        ? { complete: true, sources: [] }
        : labelRoll < 0.75
          ? { complete: false, sources: [] }
          : labelRoll < 0.9
            ? { complete: true, sources: [{ kind: 'indexed' as const, recordId: 'r1' }] }
            : { complete: true, sources: [{ kind: 'indexed' as const, recordId: 'r9' }] };
    return {
      memoryId: `w${String(i)}`,
      orgId: RECALL_ORG,
      scope,
      ownerId,
      agentKey: scope === 'agent' ? rng.pick(['agent-1', 'agent-2']) : null,
      sessionId: scope === 'agent' ? null : rng.next() < 0.7 ? HERE : 'ses-other',
      runId: null,
      origin: 'model',
      kind: rng.next() < 0.15 ? 'preference' : 'fact',
      content: `Note ${wordOf(i)} filed.`,
      status: rng.next() < 0.9 ? 'accepted' : 'proposed',
      label,
      // Some say that their label leaves a read out, and some do not say.
      ...(labelRoll < 0.5 || labelRoll >= 0.65 ? { unnamedReads: false } : labelRoll < 0.58 ? { unnamedReads: true } : {}),
      createdAt: 1_000 + i,
      updatedAt: 1_000 + i,
      reviewedBy: null,
      reviewedAt: null,
      replaces: null,
      supersededBy: null,
    };
  };
  let i = 0;
  while (i < ROWS) {
    const depth = 1 + rng.int(4);
    const room = Math.min(depth, ROWS - i);
    const chain = Array.from({ length: room }, (_, k) => base(i + k));
    // A correction stays in its predecessor's scope, owner and conversation.
    for (let k = 1; k < chain.length; k += 1) {
      const first = chain[0]!;
      chain[k] = {
        ...chain[k]!,
        scope: first.scope,
        ownerId: first.ownerId,
        agentKey: first.agentKey,
        sessionId: first.sessionId,
      };
      chain[k - 1] = { ...chain[k - 1]!, supersededBy: chain[k]!.memoryId };
    }
    rows.push(...chain);
    depths.push(room);
    i += room;
  }
  // Too rare to wait for: an agent's memory from a file the person reads, that may leave a read out or doesn't say; theirs and somebody else's.
  for (const agentKey of ['agent-1', 'agent-2'])
    for (const ownerId of [ME, 'bob'])
      for (const unnamedReads of [true, undefined]) {
        const label = { complete: true, sources: [{ kind: 'indexed' as const, recordId: 'r1' }] };
        rows.push({ ...base(i), scope: 'agent', agentKey, sessionId: null, ownerId, status: 'accepted', label, unnamedReads });
        i += 1;
      }
  return { rows, depths };
}

interface Subject {
  name: string;
  policy: MemoryPolicy;
  agentKey: string | null;
  shared: boolean;
}

const SUBJECTS: Subject[] = [
  { name: 'user mode, own chat', policy: { mode: 'user', review: 'auto' }, agentKey: null, shared: false },
  { name: 'user mode, shared chat', policy: { mode: 'user', review: 'auto' }, agentKey: null, shared: true },
  { name: 'agent mode, agent-1, own chat', policy: { mode: 'agent', review: 'auto' }, agentKey: 'agent-1', shared: false },
  { name: 'agent mode, agent-2, shared chat', policy: { mode: 'agent', review: 'auto' }, agentKey: 'agent-2', shared: true },
];

/** The rules, restated independently of the service: whether `row` may be given to the subject's run. */
function servable(row: MemoryEntry, s: Subject, readable: ReadonlySet<string>): boolean {
  if (row.status !== 'accepted' || row.label?.complete !== true) return false;
  if (row.supersededBy !== null) return false;
  // A label that leaves a read out, or doesn't say, can be checked for nobody but the memory's owner.
  if (row.ownerId !== ME && row.unnamedReads !== false) return false;
  if (!row.label.sources.every((src) => src.kind === 'indexed' && readable.has(src.recordId))) return false;
  switch (row.scope) {
    case 'user':
      return row.ownerId === ME && !s.shared;
    case 'session':
      return row.ownerId === ME && row.sessionId === HERE;
    case 'agent':
      return s.policy.mode === 'agent' && s.agentKey !== null && row.agentKey === s.agentKey;
  }
}

/** What a run is given unasked: of what it may find, only what is known to be learned from no source. */
const givable = (row: MemoryEntry, s: Subject, readable: ReadonlySet<string>): boolean =>
  servable(row, s, readable) && row.label?.sources.length === 0 && row.unnamedReads === false;

const seeds = (process.env['MEMORY_RECALL_WORLD_SEEDS'] ?? '7,12345,424242')
  .split(',')
  .map((x) => Number(x.trim()))
  .filter((n) => Number.isInteger(n));

describe('MEM-05a.1 generated worlds: the read path against an independent reference', function () {
  this.timeout(60_000);

  it('the generator varies every rule dimension, and its supersession depths differ between seeds', () => {
    const seen = {
      owners: new Set<string>(),
      scopes: new Set<string>(),
      agents: new Set<string | null>(),
      labels: new Set<string>(),
      statuses: new Set<string>(),
      depths: new Set<number>(),
    };
    const histograms = new Set<string>();
    for (const seed of seeds) {
      const world = generate(seed);
      for (const r of world.rows) {
        seen.owners.add(r.ownerId);
        seen.scopes.add(r.scope);
        seen.agents.add(r.agentKey);
        seen.statuses.add(r.status);
        seen.labels.add(
          r.label === null ? 'none' : !r.label.complete ? 'incomplete' : r.label.sources.map((s) => (s.kind === 'indexed' ? s.recordId : '?')).join(',') || 'empty',
        );
      }
      for (const d of world.depths) seen.depths.add(d);
      histograms.add(JSON.stringify([1, 2, 3, 4].map((d) => world.depths.filter((x) => x === d).length)));
    }
    expect([...seen.owners].sort()).to.deep.equal(['alice', 'bob', 'carol']);
    expect([...seen.scopes].sort()).to.deep.equal(['agent', 'session', 'user']);
    expect(seen.agents.size).to.be.greaterThan(2);
    expect([...seen.labels].sort()).to.deep.equal(['empty', 'incomplete', 'r1', 'r9']);
    expect([...seen.statuses].sort()).to.deep.equal(['accepted', 'proposed']);
    expect([...seen.depths].sort()).to.deep.equal([1, 2, 3, 4]);
    if (seeds.length > 1) expect(histograms.size).to.be.greaterThan(1);
  });

  for (const seed of seeds) {
    for (const subject of SUBJECTS) {
      it(`seed ${String(seed)}, ${subject.name}: a search answers exactly the servable row, the pin holds only givable rows`, async () => {
        const { rows } = generate(seed);
        const store = new InMemoryMemoryStore();
        for (const row of rows) await store.propose(row);
        const records = new InMemoryRecordReadAccess().grant(`Bearer ${ME}`, 'r1');
        const readable = new Set(['r1']);
        let pinned: unknown = null;
        const service = new MemoryService({
          chats: { readByOthers: async () => false },
          store,
          settings: { read: async () => subject.policy },
          access: new SharedCitationService(records),
          runs: {
            readClaimSubject: async () => ({
              run: {
                actorId: ME,
                agentKey: subject.agentKey ?? undefined,
                sessionId: HERE,
                ...(subject.shared ? { sessionRole: 'collaborator' } : {}),
              },
              pinned,
            }),
            readEnding: async () => null,
          } as unknown as Pick<ExecutionStore, 'readClaimSubject' | 'readEnding'>,
          actors: { authorize: async () => ({ authorization: `Bearer ${ME}` }) },
        });
        const admission = await service.admission({
          orgId: RECALL_ORG,
          actorId: ME,
          sessionId: HERE,
          authorization: `Bearer ${ME}`,
          ...(subject.agentKey !== null ? { agentKey: subject.agentKey } : {}),
          query: 'Note filed',
        });
        const pin = memoryPin(admission, subject.shared) ?? { recalled: [], writeScopes: [] };
        pinned = { spec: { extensions: { 'x.pipeshub': { memory: pin } } } };
        const byId = new Map(rows.map((r) => [r.memoryId, r]));
        for (const id of pin.recalled) {
          expect(givable(byId.get(id)!, subject, readable), `pinned ${id}`).to.equal(true);
        }
        expect(pin.recalled.length).to.be.at.most(MAX_RECALLED_MEMORIES);
        for (const row of rows) {
          const found = (await service.searchForRun(RECALL_ORG, 'run-w', wordOf(Number(row.memoryId.slice(1))))).map(
            (m) => m.memoryId,
          );
          expect(found, `search for ${row.memoryId}`).to.deep.equal(servable(row, subject, readable) ? [row.memoryId] : []);
        }
        const fetched = (await service.recallForRun(RECALL_ORG, 'run-w')).map((m) => m.memoryId);
        for (const id of fetched) expect(givable(byId.get(id)!, subject, readable), `fetched ${id}`).to.equal(true);
      });
    }
  }
});
