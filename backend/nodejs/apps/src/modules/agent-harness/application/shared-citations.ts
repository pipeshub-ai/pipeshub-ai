import { performance } from 'perf_hooks';
import {
  RecordAccessUnavailableError,
  RecordReadAccess,
  SourceStatus,
} from '../ports/record-access';
import {
  CitationAccess,
  CitationDecision,
} from '../projection/citation-access';
import {
  CheckedSource,
  messageSources,
  sourceKey,
} from '../projection/citation-source';
import {
  LabelledTurn,
  labelPasses,
  MAX_LABEL_MEMORIES,
  TurnLabel,
} from '../domain/turn-labels';
import type { MemoryEntry } from '../domain/memory';
import type { MemoryStore } from '../ports/memory-store';
import type { ChatSessionRepository } from '../ports/chat-session-repository';
import {
  elapsedMs,
  harnessLogMeta,
  HarnessLogger,
  silentHarnessLogger,
} from './harness-log';

/** A viewer of a conversation they do not own, and where they are looking. */
export interface CitationViewer {
  /** Their own bearer credential, as their request carried it. */
  authorization: string | undefined;
  orgId: string;
  /** Who they are, as their request was verified: the memory holders of an answer are checked for them. */
  userId?: string;
  /** Absent where no conversation is looked at (a memory list, P7.3). */
  sessionId?: string;
  runId?: string;
  requestId?: string;
  surface: 'stream' | 'conversation' | 'admission' | 'approval' | 'memory';
  /** How long this view's check may take: a read's own budget. The authority's when not given. */
  timeoutMs?: number;
}

/**
 * What the reader check of an answer's memory holders reads (ADR-MEM-06 E4): the kept memories that exist now (an
 * erased one is absent), and whether a reader may open a conversation now.
 */
export interface MemoryHolderAccess {
  memories: Pick<MemoryStore, 'byIds'>;
  sessions: Pick<ChatSessionRepository, 'findStreamAccess'>;
}

/** How many rounds of memories carried by other memories' labels one check follows; deeper reads as failing. */
const MAX_HOLDER_DEPTH = 4;

type Tally = { allowed: number; denied: number; unverifiable: number };

const viewerFields = (
  viewer: CitationViewer,
): Pick<
  CitationViewer,
  'orgId' | 'sessionId' | 'runId' | 'requestId' | 'surface'
> => ({
  orgId: viewer.orgId,
  sessionId: viewer.sessionId,
  runId: viewer.runId,
  requestId: viewer.requestId,
  surface: viewer.surface,
});

const DECISION_OF: Record<SourceStatus, CitationDecision> = {
  readable: 'shown',
  denied: 'denied',
  unresolved: 'unverifiable',
};

/**
 * Told, with the reason, when a check could not be made: for a caller that must not read that as "does not pass". One
 * whose answer is for good throws from it.
 */
export type CheckUnavailable = (reason: string) => void;

/** Reasons a check was not made that trying again does not change. */
export const NEVER_SETTLED: ReadonlySet<string> = new Set([
  'not_configured',
  'no_credential',
  'no_identity',
  'too_deep',
]);

/** The suffix of a per-kind count field: `liveUnverifiable`, `indexedAllowed`. */
const KIND_FIELD: Record<keyof Tally, string> = {
  allowed: 'Allowed',
  denied: 'Denied',
  unverifiable: 'Unverifiable',
};

const TALLY_OF: Record<CitationDecision, keyof Tally> = {
  shown: 'allowed',
  denied: 'denied',
  unverifiable: 'unverifiable',
};

/**
 * The one batched permission check per shared view (P1b C-6, C-18): a
 * stream subscription or a conversation read asks once for every source its
 * citations name, with the viewer's own credential. Fails closed: when the
 * check cannot be made every citation but a web page's is hidden and the
 * failure is logged; a source the answer leaves out is hidden too. Log
 * lines carry counts per reason and, flat, per kind and reason
 * (`liveUnverifiable`), never a hidden source's id.
 */
export class SharedCitationService {
  constructor(
    private readonly records: RecordReadAccess | null,
    private readonly logger: HarnessLogger = silentHarnessLogger,
    private readonly holders: MemoryHolderAccess | null = null,
  ) {}

  /** False without a record-access port: such a service can only hide every record citation. */
  checksRecords(): boolean {
    return this.records !== null;
  }

  async decide(
    viewer: CitationViewer,
    sources: Iterable<CheckedSource>,
    unavailable: CheckUnavailable = () => undefined,
  ): Promise<CitationAccess> {
    const distinct = new Map<string, CheckedSource>();
    for (const source of sources) {
      if (!distinct.has(sourceKey(source)))
        distinct.set(sourceKey(source), source);
    }
    if (distinct.size === 0) return CitationAccess.denyRecords();
    const started = performance.now();
    const fields = { ...viewerFields(viewer), records: distinct.size };
    const statuses = await this.lookup(viewer, distinct);
    if (typeof statuses === 'string') {
      this.logger.warn(
        'citations.access_check_failed',
        harnessLogMeta('citations.access_check_failed', {
          ...fields,
          reason: statuses,
          ms: elapsedMs(started),
          choice: 'hide_record_citations',
        }),
      );
      unavailable(statuses);
      return CitationAccess.denyRecords(true);
    }
    const decisions = new Map<string, CitationDecision>();
    const total: Tally = { allowed: 0, denied: 0, unverifiable: 0 };
    const byKind: Record<string, number> = {};
    for (const [key, source] of distinct) {
      const status = statuses.get(key);
      const decision = status === undefined ? 'denied' : DECISION_OF[status];
      decisions.set(key, decision);
      total[TALLY_OF[decision]] += 1;
      for (const [tally, suffix] of Object.entries(KIND_FIELD)) {
        const field = `${source.kind}${suffix}`;
        byKind[field] =
          (byKind[field] ?? 0) + (TALLY_OF[decision] === tally ? 1 : 0);
      }
    }
    this.logger.info(
      'citations.access_checked',
      harnessLogMeta('citations.access_checked', {
        ...fields,
        ...total,
        ...byKind,
        ms: elapsedMs(started),
      }),
    );
    return CitationAccess.from(decisions);
  }

  /**
   * The turns whose label passes for the viewer (P2.5a): complete, and every
   * source readable with the viewer's own credential, in one batch over every
   * label. Nothing is remembered between calls, so a revoked permission is
   * seen by the next one. Fails closed: when the check cannot be made no turn
   * passes, `unavailable` is told, and the failure is logged once.
   */
  async passingTurns(
    viewer: CitationViewer,
    turns: readonly LabelledTurn[],
    unavailable: CheckUnavailable = () => undefined,
  ): Promise<Set<string>> {
    const checked = await this.checkTurns(viewer, turns, 'stub_turns');
    if (checked instanceof Set) return checked;
    unavailable(checked.unavailable);
    return new Set();
  }

  /**
   * `passingTurns` for a caller that must answer an outage as an error, not as "none pass": a check that cannot be
   * made is `{ unavailable: reason }`, logged once with `choice`.
   */
  async checkTurns(
    viewer: CitationViewer,
    turns: readonly LabelledTurn[],
    choice: string,
  ): Promise<Set<string> | { unavailable: string }> {
    const passed = new Set<string>();
    if (turns.length === 0) return passed;
    const complete = turns.filter((turn) => turn.label?.complete === true);
    const distinct = new Map<string, CheckedSource>();
    for (const turn of complete) {
      for (const source of turn.label?.sources ?? []) {
        distinct.set(sourceKey(source), source);
      }
    }
    const started = performance.now();
    const fields = {
      ...viewerFields(viewer),
      labels: turns.length,
      incomplete: turns.length - complete.length,
      sources: distinct.size,
    };
    let statuses: ReadonlyMap<string, SourceStatus> = new Map();
    if (distinct.size > 0) {
      const looked = await this.lookup(viewer, distinct);
      if (typeof looked === 'string') {
        this.logger.warn(
          'turn_labels.access_check_failed',
          harnessLogMeta('turn_labels.access_check_failed', {
            ...fields,
            reason: looked,
            ms: elapsedMs(started),
            choice,
          }),
        );
        return { unavailable: looked };
      }
      statuses = looked;
    }
    for (const turn of complete) {
      if (labelPasses(turn.label, statuses)) passed.add(turn.id);
    }
    this.logger.info(
      'turn_labels.access_checked',
      harnessLogMeta('turn_labels.access_checked', {
        ...fields,
        passed: passed.size,
        stubbed: turns.length - passed.size,
        ms: elapsedMs(started),
      }),
    );
    return passed;
  }

  /**
   * The answers another person wrote that the viewer may see (ADR-MEM-06 E4, the reader check): those whose label
   * passes (`passingTurns`) and every kept memory that reached whose model passes for the viewer. A memory passes
   * when it still exists, its own label passes (its sources, and the memories it carries, followed in turn), and the
   * viewer wrote it or may open the conversation it was learned in now; one learned in no conversation passes for its
   * author alone. Callers pass only turns the viewer did not write: an actor always sees their own answers. Fails
   * closed: when the memories cannot be checked, no answer that names one passes, and the failure is logged once.
   * `unavailable` as in `decide`.
   */
  async passingAnswers(
    viewer: CitationViewer,
    turns: readonly LabelledTurn[],
    unavailable: CheckUnavailable = () => undefined,
  ): Promise<Set<string>> {
    const passed = await this.passingTurns(viewer, turns, unavailable);
    const holding = turns.filter(
      (turn) => passed.has(turn.id) && (turn.label?.memories?.length ?? 0) > 0,
    );
    if (holding.length === 0) return passed;
    const started = performance.now();
    const failing = await this.failingHolders(
      viewer,
      new Set(holding.flatMap((turn) => turn.label?.memories ?? [])),
    );
    const fields = {
      ...viewerFields(viewer),
      labels: holding.length,
      ms: elapsedMs(started),
    };
    if (typeof failing === 'string') {
      this.logger.warn(
        'memory_holders.check_failed',
        harnessLogMeta('memory_holders.check_failed', {
          ...fields,
          reason: failing,
          choice: 'stub_turns',
        }),
      );
      unavailable(failing);
      for (const turn of holding) passed.delete(turn.id);
      return passed;
    }
    let stubbed = 0;
    for (const turn of holding) {
      if ((turn.label?.memories ?? []).some((id) => failing.has(id))) {
        passed.delete(turn.id);
        stubbed += 1;
      }
    }
    this.logger.info(
      'memory_holders.checked',
      harnessLogMeta('memory_holders.checked', {
        ...fields,
        holders: failing.size,
        stubbed,
      }),
    );
    return passed;
  }

  /**
   * Of `memoryIds`, those that do not pass for the viewer; a reason string when the check could not be made. The
   * memories a holder's label carries are followed, so a memory proposed from an answer that restated another brings
   * that one's check with it.
   */
  private async failingHolders(
    viewer: CitationViewer,
    memoryIds: ReadonlySet<string>,
  ): Promise<Set<string> | string> {
    if (this.holders === null) return 'not_configured';
    const userId = viewer.userId;
    if (userId === undefined || userId === '') return 'no_identity';
    const failingIds = new Set<string>();
    const labelled: LabelledTurn[] = [];
    let entries: Map<string, MemoryEntry | null> | undefined;
    try {
      entries = await this.heldEntries(viewer.orgId, memoryIds);
      if (entries === undefined) return 'too_deep';
      const opened = new Map<string, boolean>();
      for (const [id, entry] of entries) {
        if (
          entry === null ||
          !(await this.mayOpen(viewer, userId, entry, opened))
        ) {
          failingIds.add(id);
        } else labelled.push({ id, label: sourcesOnly(entry.label) });
      }
    } catch (error) {
      return error instanceof Error ? error.name : 'unavailable';
    }
    // The memories' own sources, in one batch with the viewer's credential; a failed check passes none.
    const sourcesPass = await this.checkTurns(viewer, labelled, 'stub_turns');
    if (!(sourcesPass instanceof Set)) return sourcesPass.unavailable;
    for (const { id } of labelled) if (!sourcesPass.has(id)) failingIds.add(id);
    // A held memory fails when it, or any memory its label carries, fails.
    const fails = (id: string, seen: Set<string>): boolean => {
      if (failingIds.has(id)) return true;
      if (seen.has(id)) return false;
      seen.add(id);
      return (entries.get(id)?.label?.memories ?? []).some((carried) =>
        fails(carried, seen),
      );
    };
    return new Set([...memoryIds].filter((id) => fails(id, new Set())));
  }

  /**
   * For a view that asks about records itself: the sources each of `memoryIds` was learned from, with those of the
   * memories it carries, or null for one the viewer may not have whatever its sources (`passingAnswers` says which).
   * Rejects when that can't be read or they go too deep to follow. Past `deadline` (epoch ms) nothing more is asked.
   */
  async heldSources(
    viewer: Pick<CitationViewer, 'orgId' | 'sessionId'> & { userId: string },
    memoryIds: readonly string[],
    deadline?: number,
  ): Promise<Map<string, CheckedSource[] | null>> {
    if (this.holders === null) throw new Error('not_configured');
    const entries = await this.heldEntries(viewer.orgId, memoryIds, deadline);
    // Not followed to their end: nobody has said that the viewer may not have them.
    if (entries === undefined) throw new Error('too_deep');
    const opened = new Map<string, boolean>();
    const own = new Map<string, CheckedSource[] | null>();
    for (const [id, entry] of entries)
      own.set(
        id,
        entry?.label?.complete === true &&
          // One that leaves a read out, or doesn't say, can be checked for nobody but its owner.
          (entry.unnamedReads === false || entry.ownerId === viewer.userId) &&
          (await this.mayOpen(viewer, viewer.userId, entry, opened, deadline))
          ? entry.label.sources
          : null,
      );
    return new Map(
      memoryIds.map((id) => {
        const carried = new Set([id]);
        for (const at of carried)
          for (const next of entries.get(at)?.label?.memories ?? [])
            carried.add(next);
        const sources = [...carried].map((at) => own.get(at) ?? null);
        return [
          id,
          sources.includes(null) ? null : sources.flatMap((s) => s ?? []),
        ];
      }),
    );
  }

  /** The memories with those their labels carry, null for one that is gone; undefined when they go too deep to follow. */
  private async heldEntries(
    orgId: string,
    memoryIds: Iterable<string>,
    deadline?: number,
  ): Promise<Map<string, MemoryEntry | null> | undefined> {
    const entries = new Map<string, MemoryEntry | null>();
    let wave = [...new Set(memoryIds)];
    for (let depth = 0; wave.length > 0; depth += 1) {
      // No id of a wave is in `entries` yet, so this is what they would hold with it.
      if (
        depth >= MAX_HOLDER_DEPTH ||
        entries.size + wave.length > MAX_LABEL_MEMORIES
      )
        return undefined;
      refusePast(deadline);
      const found = (await this.holders?.memories.byIds(orgId, wave)) ?? [];
      const byId = new Map(found.map((entry) => [entry.memoryId, entry]));
      for (const id of wave) entries.set(id, byId.get(id) ?? null);
      wave = [
        ...new Set(wave.flatMap((id) => byId.get(id)?.label?.memories ?? [])),
      ].filter((id) => !entries.has(id));
    }
    return entries;
  }

  /** The viewer wrote the memory, or may open now the conversation it was learned in; `opened` holds those asked before. */
  private async mayOpen(
    viewer: Pick<CitationViewer, 'orgId' | 'sessionId'>,
    userId: string,
    entry: MemoryEntry,
    opened: Map<string, boolean>,
    deadline?: number,
  ): Promise<boolean> {
    if (entry.ownerId === userId) return true;
    if (entry.sessionId === null) return false;
    // The conversation being shown: the route that shows it has already found the viewer among its readers.
    if (entry.sessionId === viewer.sessionId) return true;
    const key = JSON.stringify([entry.sessionId, entry.agentKey]);
    const before = opened.get(key);
    if (before !== undefined) return before;
    refusePast(deadline);
    const access = await this.holders?.sessions.findStreamAccess({
      orgId: viewer.orgId,
      actorId: userId,
      sessionId: entry.sessionId,
      ...(entry.agentKey !== null ? { agentKey: entry.agentKey } : {}),
    });
    const isOpen = access !== null && access !== undefined;
    opened.set(key, isOpen);
    return isOpen;
  }

  /** The record authorization's answer with the viewer's own credential, or why it could not be asked. */
  private async lookup(
    viewer: CitationViewer,
    sources: ReadonlyMap<string, CheckedSource>,
  ): Promise<ReadonlyMap<string, SourceStatus> | string> {
    if (this.records === null) return 'not_configured';
    if (viewer.authorization === undefined || viewer.authorization === '') {
      return 'no_credential';
    }
    try {
      return await this.records.decide({
        authorization: viewer.authorization,
        sources: [...sources.values()],
        ...(viewer.timeoutMs !== undefined && { timeoutMs: viewer.timeoutMs }),
      });
    } catch (error) {
      return error instanceof RecordAccessUnavailableError
        ? error.reason
        : 'unavailable';
    }
  }

  /** Conversation messages as a viewer who does not own them may see them. */
  async messagesFor<T>(viewer: CitationViewer, messages: T): Promise<T> {
    const access = await this.decide(viewer, messageSources(messages));
    return access.messages(messages);
  }
}

/** Nobody waits for the answer any more: what is not asked yet stays unasked. */
const refusePast = (deadline: number | undefined): void => {
  if (deadline !== undefined && Date.now() >= deadline)
    throw new Error('past_deadline');
};

/** A memory's label without the memories it carries, which the holder walk checks on its own. */
const sourcesOnly = (label: TurnLabel | null): TurnLabel | null => {
  if (label === null) return null;
  const { memories: _carried, ...rest } = label;
  return rest;
};
