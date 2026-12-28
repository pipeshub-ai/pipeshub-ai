/**
 * The arms the recall suite compares and the metrics it reports. An arm answers two questions about a world: which
 * memories an admission would pin for a request (`pinned`, in order, at most 20), and which a `recall_memories` search
 * would find (`searched`, at most 10). The BM25 arms call the production functions on the production listing, not a
 * copy of them; only the rows they are given differ.
 */
import {
  currentRecallable,
  MAX_RECALLED_MEMORIES,
  MAX_SEARCHED_MEMORIES,
  memoryPin,
  MemoryEntry,
  MemoryPolicy,
  RecallSubject,
  recallCandidates,
} from '../../../../src/modules/agent-harness/domain/memory';
import { InMemoryMemoryStore } from '../../../../src/modules/agent-harness/adapters/in-memory-memory-store';
import { InMemoryRecordReadAccess } from '../../../../src/modules/agent-harness/adapters/in-memory-record-access';
import { MemoryService } from '../../../../src/modules/agent-harness/application/memory-service';
import { SharedCitationService } from '../../../../src/modules/agent-harness/application/shared-citations';
import type { ExecutionStore } from '../../../../src/modules/agent-harness/ports/execution-store';
import {
  memoryTerms,
  searchOrder,
} from '../../../../src/modules/agent-harness/domain/memory-ranking';
import {
  RECALL_ORG,
  RECALL_PERSON,
  RECALL_SESSION,
  RecallCase,
  WorldRow,
} from './memory-recall-corpus';

export const RECALL_POLICY: MemoryPolicy = { mode: 'user', review: 'auto' };
export const RECALL_SUBJECT: RecallSubject = {
  actorId: RECALL_PERSON,
  agentKey: null,
  sessionId: RECALL_SESSION,
};

export interface ArmAnswer {
  pinned: string[];
  searched: string[];
}

export interface World {
  rows: readonly WorldRow[];
  /** `MemoryService` over a store holding exactly these rows: today's production read path. */
  service: () => Promise<MemoryService>;
}

export type Arm = (world: World, query: string) => Promise<ArmAnswer>;

const RUN_ID = 'run-recall';

/** The service as the worker host builds it, with no label to fail: every row's label has no source to lose. */
export function worldOf(rows: readonly WorldRow[]): World {
  let built: Promise<MemoryService> | null = null;
  return {
    rows,
    service: () => {
      if (built === null) {
        built = (async () => {
          const store = new InMemoryMemoryStore();
          for (const { entry } of rows) await store.propose(entry);
          const pinned = new Map<string, unknown>();
          return Object.assign(
            new MemoryService({
              chats: { readByOthers: async () => false },
              store,
              settings: { read: async () => RECALL_POLICY },
              access: new SharedCitationService(new InMemoryRecordReadAccess()),
              runs: {
                readClaimSubject: async () =>
                  ({
                    run: {
                      actorId: RECALL_PERSON,
                      agentKey: undefined,
                      sessionId: RECALL_SESSION,
                    },
                    pinned: pinned.get(RUN_ID) ?? null,
                  }) as never,
                readEnding: async () => null,
              } as unknown as Pick<ExecutionStore, 'readClaimSubject' | 'readEnding'>,
              actors: { authorize: async () => ({ authorization: `Bearer ${RECALL_PERSON}` }) },
            }),
            { pinnedRuns: pinned },
          );
        })();
      }
      return built;
    },
  };
}

const ids = (entries: readonly MemoryEntry[]): string[] =>
  entries.map((e) => e.memoryId);

const pinnedFrom = (entries: readonly MemoryEntry[], query: string): string[] =>
  ids(
    recallCandidates(entries, RECALL_SUBJECT, RECALL_POLICY, query).slice(
      0,
      MAX_RECALLED_MEMORIES,
    ),
  );

const searchedFrom = (entries: readonly MemoryEntry[], query: string): string[] =>
  ids(
    searchOrder(
      currentRecallable(entries, RECALL_SUBJECT, RECALL_POLICY),
      query,
    ).slice(0, MAX_SEARCHED_MEMORIES),
  );

export const noMemoryArm: Arm = async () => ({ pinned: [], searched: [] });

/** Every servable memory in context: the reference set, and what it costs. */
export const allServableArm: Arm = async (world) => {
  const all = ids(
    currentRecallable(
      world.rows.map((r) => r.entry),
      RECALL_SUBJECT,
      RECALL_POLICY,
    ),
  );
  return { pinned: all, searched: all };
};

/**
 * Today's production path, through `MemoryService`: `admission` for the pin (bounded by `memoryPin`), then
 * `searchForRun` over the run that pin makes, so a change to the listing, its bound or the label check moves this arm.
 */
export const bm25NowArm: Arm = async (world, query) => {
  const service = (await world.service()) as MemoryService & { pinnedRuns: Map<string, unknown> };
  const admission = await service.admission({
    orgId: RECALL_ORG,
    actorId: RECALL_PERSON,
    sessionId: RECALL_SESSION,
    authorization: `Bearer ${RECALL_PERSON}`,
    query,
  });
  const pin = memoryPin(admission, false) ?? { recalled: [], writeScopes: [] };
  service.pinnedRuns.set(RUN_ID, {
    spec: { extensions: { 'x.pipeshub': { memory: pin } } },
  });
  const searched = await service.searchForRun(RECALL_ORG, RUN_ID, query);
  return { pinned: pin.recalled, searched: searched.map((m) => m.memoryId) };
};

/** The same functions over every row of the person's memories: the target MEM-05b must reproduce. */
export const bm25OracleArm: Arm = async (world, query) => {
  const all = world.rows.map((r) => r.entry);
  return { pinned: pinnedFrom(all, query), searched: searchedFrom(all, query) };
};

/** A ranker that never hides a superseded row: the control that proves the next-turn gate can fail. */
export const supersededBlindArm: Arm = async (world, query) =>
  bm25NowArm(
    worldOf(world.rows.map((r) => ({ ...r, entry: { ...r.entry, supersededBy: null } }))),
    query,
  );

/** Matches only, never padding: what MEM-05i makes the pin look like. */
export const matchedOnlyArm: Arm = async (world, query) => {
  const searched = (await bm25OracleArm(world, query)).searched;
  return { pinned: searched, searched };
};

/** A later slice adds its ranker here; the runner reports it beside the baselines. */
export const candidateArms: Record<string, Arm> = {};

export const BASELINE_ARMS: ReadonlyArray<readonly [string, Arm]> = [
  ['noMemory', noMemoryArm],
  ['allServable', allServableArm],
  ['bm25Now', bm25NowArm],
  ['bm25Oracle', bm25OracleArm],
];

// ---- metrics ----

export interface CaseResult {
  caseId: string;
  slice: RecallCase['slice'];
  needed: number;
  neededPinned: number;
  neededSearched: number;
  /** The same with the person's earlier message added to the query (a follow-up's offline arm). */
  neededPinnedWithHistory: number;
  neededSearchedWithHistory: number;
  forbiddenServed: number;
  pinnedCount: number;
  searchedCount: number;
  /** Pinned memories that are not standing preferences and share no word with the request. */
  unmatchedPinned: number;
}

const count = (want: readonly string[], got: readonly string[]): number =>
  want.filter((id) => got.includes(id)).length;

export async function runCase(
  arm: Arm,
  world: World,
  c: RecallCase,
  scale: string,
): Promise<CaseResult> {
  const local = (id: string): string => `${c.id}:${scale}:${id}`;
  const needed = c.needed.map(local);
  const forbidden = c.forbidden.map(local);
  const answer = await arm(world, c.request);
  const withHistory =
    c.history.length === 0
      ? answer
      : await arm(world, `${c.history[c.history.length - 1]!} ${c.request}`);
  const asked = new Set(memoryTerms(c.request));
  const byId = new Map(world.rows.map((r) => [r.entry.memoryId, r.entry]));
  const unmatchedPinned = answer.pinned.filter((id) => {
    const entry = byId.get(id);
    if (entry === undefined || entry.kind === 'preference') return false;
    return !memoryTerms(entry.content).some((t) => asked.has(t));
  }).length;
  return {
    caseId: c.id,
    slice: c.slice,
    needed: needed.length,
    neededPinned: count(needed, answer.pinned),
    neededSearched: count(needed, answer.searched),
    neededPinnedWithHistory: count(needed, withHistory.pinned),
    neededSearchedWithHistory: count(needed, withHistory.searched),
    forbiddenServed:
      count(forbidden, answer.pinned) + count(forbidden, answer.searched),
    pinnedCount: answer.pinned.length,
    searchedCount: answer.searched.length,
    unmatchedPinned,
  };
}

export interface SliceMetrics {
  cases: number;
  needed: number;
  /** Cases whose every needed memory was pinned / found. */
  pinnedHits: number;
  searchedHits: number;
  pinnedHitsWithHistory: number;
  searchedHitsWithHistory: number;
  forbiddenServed: number;
  unmatchedPinned: number;
  pinnedAvg: number;
  searchedAvg: number;
}

export function aggregate(results: readonly CaseResult[]): SliceMetrics {
  const sum = (f: (r: CaseResult) => number): number =>
    results.reduce((a, r) => a + f(r), 0);
  const hit = (got: number, r: CaseResult): number => (r.needed > 0 && got === r.needed ? 1 : 0);
  const n = results.length || 1;
  return {
    cases: results.length,
    needed: sum((r) => r.needed),
    pinnedHits: sum((r) => hit(r.neededPinned, r)),
    searchedHits: sum((r) => hit(r.neededSearched, r)),
    pinnedHitsWithHistory: sum((r) => hit(r.neededPinnedWithHistory, r)),
    searchedHitsWithHistory: sum((r) => hit(r.neededSearchedWithHistory, r)),
    forbiddenServed: sum((r) => r.forbiddenServed),
    unmatchedPinned: sum((r) => r.unmatchedPinned),
    pinnedAvg: sum((r) => r.pinnedCount) / n,
    searchedAvg: sum((r) => r.searchedCount) / n,
  };
}
