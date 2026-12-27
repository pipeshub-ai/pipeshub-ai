import { earlierRunLabel, pinsHistory } from '../domain/admission';
import { forEnumeratedOrg } from '../../../libs/context/orgContext';
import {
  HarnessMemoryRefusedError,
  HarnessNotFoundError,
  HarnessUnavailableError,
  MemoryCheckUnavailableError,
} from '../domain/errors';
import { CHILD_MAX_DEPTH } from '../domain/child-runs';
import { childOf, HarnessRun } from '../domain/execution';
import {
  DECLASSIFIED_LABEL,
  heldOf,
  isCurrent,
  isMemoryKind,
  isMemoryScope,
  MAX_MEMORY_LIST,
  MAX_PROPOSALS_PER_RUN,
  MAX_RECALLED_MEMORIES,
  MAX_SEARCH_CANDIDATES,
  MAX_SEARCHED_MEMORIES,
  MemoryAdmission,
  MemoryEntry,
  MemoryKind,
  MemoryPin,
  MemoryPolicy,
  MemoryScope,
  MemoryStatus,
  memoryContent,
  memoryView,
  MemoryView,
  namesAllTo,
  newestFirst,
  proposedMemoryId,
  recallableFor,
  recallCandidates,
  currentRecallable,
  learnedFromNothing,
  RecallSubject,
  settlement,
  UNACCEPTED_STATUSES,
  writeScopes,
} from '../domain/memory';
import { relevanceScores, searchOrder } from '../domain/memory-ranking';
import { tombstoneFor, tombstoneIdOf } from '../domain/memory-tombstones';
import type { ActorAuthority } from '../ports/schedules';
import type { JournalEvent } from '../domain/journal';
import {
  type ApprovedCallRequest,
  ownApprovalProblem,
} from '../domain/own-approval';
import {
  ANSWERS_ONLY_HISTORY_FEATURE,
  principalRefFor,
  PinnedRunSpec,
} from '../domain/run-spec';
import type { LabelledTurn, TurnLabel } from '../domain/turn-labels';
import type { ChatSessionRepository } from '../ports/chat-session-repository';
import { ExecutionStore } from '../ports/execution-store';
import {
  MemoryChange,
  MemoryFilter,
  MemorySettings,
  MemoryStore,
  PendingRun,
  PersonalMemoryChoice,
} from '../ports/memory-store';
import {
  elapsedMs,
  harnessLogMeta,
  HarnessLogger,
  silentHarnessLogger,
} from './harness-log';
import type { CitationViewer, SharedCitationService } from './shared-citations';
import { performance } from 'perf_hooks';

/** Someone reading or changing memories with their own request. */
export interface MemoryViewer {
  orgId: string;
  userId: string;
  /** Their bearer credential: the label check is made with it. */
  authorization: string | undefined;
  /** Their token is limited to certain knowledge: a memory whose sources are not all known is not found for it. */
  knowledgeLimited?: true;
  requestId?: string;
}

/** Whom an admission recalls for. */
/** How many of a turn's proposals were kept, wait for review, or are not settled yet (ADR-MEM-03 D2). */
export interface TurnMemories {
  saved: number;
  waiting: number;
  settling: number;
}

export interface MemoryRecallRequest {
  orgId: string;
  actorId: string;
  agentKey?: string;
  sessionId?: string;
  authorization?: string;
  /** The person's request, which recall is ranked against (ADR-MEM-03 D1); absent ranks by recency. */
  query?: string;
  /**
   * A run nobody is watching (a schedule's or a trigger's firing, P8a): it is
   * given its actor's memories, read with the actor's credential the firing
   * re-authorized, and proposes none (its input may be an outside payload,
   * and nobody is there to see what it kept).
   */
  unattended?: boolean;
}

/** A pinned memory as the worker gets it: content and the label its own-work label joins. */
export interface RecalledMemory {
  memoryId: string;
  scope: MemoryScope;
  kind: MemoryKind;
  content: string;
  label: TurnLabel;
  /** `MemoryEntry.unnamedReads`, beside the label: an older worker refuses a label with a field it does not know. */
  unnamedReads?: boolean;
}

export interface MemoryProposal {
  content: unknown;
  kind: unknown;
  scope: unknown;
  /** The id of the memory this one corrects (FIX-R2 C2); absent or null for a new fact. */
  replaces?: unknown;
}

export type ReviewDecision = 'accepted' | 'rejected';

/**
 * How old a pending proposal is before the sweeper settles it: well past a
 * run ending's own settlement, so the two rarely meet (meeting is harmless:
 * only pending proposals move).
 */
export const SETTLE_GRACE_MS = 60_000;
/** At most this many queries a sweep tick makes to fill its batch, after leaving out what it had to defer. */
const SETTLE_PASSES = 4;
/**
 * How long the sweep leaves an org whose policy, or a person whose switch, could not be read: above the sweep's own
 * period, doubling once, plus up to a fifth more at random so many orgs that failed together do not return together.
 * Short enough that a recovered org settles within minutes.
 */
const SETTLE_BACKOFF_MS = 2 * 60_000;
const SETTLE_BACKOFF_MAX_MS = 4 * 60_000;
const SETTLE_BACKOFF_JITTER = 0.2;

/** The back-off key of a person whose switch could not be read: theirs alone, never their whole org's. */
const personKey = (orgId: string, userId: string): string =>
  `${orgId}\u0000${userId}`;

/** `runs` taken in turn by org (each org's first, then each org's second, ...), each org's own order kept. */
/** The org and person of a person's back-off key. */
const ownerOf = (key: string): { orgId: string; ownerId: string } => {
  const [orgId = '', ownerId = ''] = key.split('\u0000');
  return { orgId, ownerId };
};

const inTurnByOrg = (runs: readonly PendingRun[]): PendingRun[] => {
  const byOrg = new Map<string, PendingRun[]>();
  for (const run of runs) {
    const queue = byOrg.get(run.orgId);
    if (queue === undefined) byOrg.set(run.orgId, [run]);
    else queue.push(run);
  }
  const turns: PendingRun[] = [];
  for (let i = 0; turns.length < runs.length; i += 1) {
    for (const queue of byOrg.values()) {
      const run = queue[i];
      if (run !== undefined) turns.push(run);
    }
  }
  return turns;
};
const OWN_SCOPES: readonly MemoryScope[] = ['user', 'session'];
const AGENT_SCOPES: readonly MemoryScope[] = ['agent'];

/** A memory id as a proposal may name it (`mem_` and 40 hex characters today). */
const MAX_MEMORY_ID_CHARS = 128;

/** Whether `entry` is the run's actor's own (user and session scope; session in this conversation) or its agent's. */
const ownedLike = (entry: MemoryEntry, run: HarnessRun): boolean => {
  switch (entry.scope) {
    case 'user':
      return entry.ownerId === run.actorId;
    case 'session':
      return entry.ownerId === run.actorId && entry.sessionId === run.sessionId;
    case 'agent':
      return run.agentKey !== undefined && entry.agentKey === run.agentKey;
  }
};

/** How often a delete re-reads a memory an edit keeps changing before it gives up (`deleteBuried`). */
const DELETE_ATTEMPTS = 3;

/** The worker's `forget_memory` (ADR-MEM-04), as its calls are journaled and approved. */
export const FORGET_MEMORY_TOOL_ID = 'pipeshub@memory/forget_memory';

/** What a run's `forget_memory` call answers once the person approved it. */
export interface ForgetOutcome {
  forgotten: boolean;
  /** `gone`: nothing to forget, it was already deleted (a retry, or the Memories page meanwhile). */
  reason?: 'gone';
}

const saidOf = (entry: MemoryEntry): Pick<RecalledMemory, 'unnamedReads'> =>
  typeof entry.unnamedReads === 'boolean'
    ? { unnamedReads: entry.unnamedReads }
    : {};

const memoryNotFound = (): HarnessMemoryRefusedError =>
  new HarnessMemoryRefusedError('MEMORY_NOT_FOUND', 'Memory not found');

const memoryNotReviewable = (
  message = 'This memory changed meanwhile; reload it',
): HarnessMemoryRefusedError =>
  new HarnessMemoryRefusedError('MEMORY_NOT_REVIEWABLE', message);

const memoryChanged = (): HarnessMemoryRefusedError =>
  new HarnessMemoryRefusedError(
    'MEMORY_CHANGED',
    'This memory changed meanwhile; reload it',
  );

/**
 * A held correction (`target_changed`) is decided only from a card that named the version it would replace: the
 * request's `expectedCurrentMemoryId` must be that version (null: it was deleted), and must be absent for any other
 * memory. A stale card, another tab or an API client that read before the hold gets `MEMORY_CHANGED` and reloads.
 */
const requireShownVersion = (
  entry: MemoryEntry,
  expected: string | null | undefined,
): void => {
  const shown =
    entry.settleReason === 'target_changed'
      ? (entry.currentHead ?? null)
      : undefined;
  if (expected !== shown) throw memoryChanged();
};

/** Corrections followed to find a memory's current version; a longer chain answers none. */
const MAX_VERSION_HOPS = 20;

/** The pin a claimed run carries (`x.pipeshub.memory`), or null. */
export function pinnedMemory(
  pinned: PinnedRunSpec | null | undefined,
): MemoryPin | null {
  const extension = pinned?.spec.extensions?.['x.pipeshub'] as
    { memory?: MemoryPin } | undefined;
  return extension?.memory ?? null;
}

export interface MemoryServiceOptions {
  store: MemoryStore;
  settings: MemorySettings;
  access: Pick<SharedCitationService, 'passingTurns' | 'checkTurns'>;
  runs: Pick<ExecutionStore, 'readClaimSubject' | 'readEnding'>;
  /** Who else reads a run's conversation now. Absent: a run is served none of its person's own memories. */
  chats?: Pick<ChatSessionRepository, 'readByOthers'>;
  /** Each person's own memory switch; absent: memory is on for everyone the policy grants it to. */
  choices?: PersonalMemoryChoice;
  /**
   * Who a run acts as, and a short-lived credential of theirs (ADR-MEM-03 D3): a memory search during a run checks
   * labels as the run's person, as admission does with their own. Absent: runs cannot search memory.
   */
  actors?: Pick<ActorAuthority, 'authorize'>;
  /**
   * The run's journal (ADR-MEM-04 D3): a forget is made only from the person's own approval journaled there. Absent:
   * runs cannot forget. `unnamedReads`: what a settled memory says of reads its label does not name; absent, it says
   * nothing.
   */
  journal?: {
    runEvents(orgId: string, runId: string): Promise<JournalEvent[]>;
    unnamedReads?(
      orgId: string,
      sessionId: string,
      runId: string,
      namesNothing?: boolean,
    ): Promise<boolean | undefined>;
  };
  /**
   * Memory v2 F (`HARNESS_MEMORY_STANDING`): nothing a run proposes is accepted on its own. Recall pushes a person's
   * memories into later runs unmatched (their preferences always, the rest while they hold few), and the model picks
   * the kind, so every proposal waits for its person, who sees it under the answer before it is ever pushed. A memory
   * whose correction from its owner waits is no longer served meanwhile: withdrawing is the safe direction. Absent:
   * settled by the policy.
   */
  holdForPerson?: boolean;
  logger?: HarnessLogger;
  now?: () => number;
  /** The sweep's back-off jitter, in [0, 1). */
  random?: () => number;
}

/** Makes the memory service the harness binds; an edition binds its own at `AGENT_HARNESS_MEMORY_SERVICE_FACTORY`. */
export type MemoryServiceFactory = (
  options: MemoryServiceOptions,
) => MemoryService;
export const AGENT_HARNESS_MEMORY_SERVICE_FACTORY =
  'AgentHarnessMemoryServiceFactory';

/**
 * Governed memory (P7.3): the one place memories are recalled, proposed,
 * settled, reviewed, listed, edited and deleted. Every read that shows or
 * uses a memory's content passes its label with the reader's own credential
 * (`passingTurns`, P2.5a); the owner alone also sees their own memories of
 * unknown provenance, to review them. Logs carry ids and counts, never
 * content.
 */
export class MemoryService {
  protected readonly store: MemoryStore;
  private readonly settings: MemorySettings;
  private readonly access: Pick<
    SharedCitationService,
    'passingTurns' | 'checkTurns'
  >;
  private readonly runs: Pick<
    ExecutionStore,
    'readClaimSubject' | 'readEnding'
  >;
  private readonly choices: PersonalMemoryChoice | undefined;
  private readonly actors: Pick<ActorAuthority, 'authorize'> | undefined;
  private readonly journal: MemoryServiceOptions['journal'];
  private readonly chats: MemoryServiceOptions['chats'];
  private readonly holdForPerson: boolean;
  private readonly logger: HarnessLogger;
  /**
   * What the sweep leaves until `until`: an org whose memory policy, or a person (`<org>\u0000<person>`) whose switch,
   * could not be read, `misses` ticks in a row.
   */
  private readonly settleBackoff = new Map<
    string,
    { until: number; misses: number }
  >();
  protected readonly now: () => number;
  private readonly random: () => number;

  constructor(options: MemoryServiceOptions) {
    this.store = options.store;
    this.settings = options.settings;
    this.access = options.access;
    this.runs = options.runs;
    this.choices = options.choices;
    this.actors = options.actors;
    this.journal = options.journal;
    this.chats = options.chats;
    this.holdForPerson = options.holdForPerson === true;
    this.logger = options.logger ?? silentHarnessLogger;
    this.now = options.now ?? Date.now;
    this.random = options.random ?? Math.random;
  }

  /** Whether a run may search memory at all: the deployment can act as a run's person (ADR-MEM-03 D3). */
  get searchable(): boolean {
    return this.actors !== undefined;
  }

  /**
   * What `subject`'s run may find, before the label check: the actor's own, and the agent's. `unasked`: only what it
   * may be given without asking, so memories learned from a source never use up the limit.
   */
  private async eligible(
    orgId: string,
    subject: RecallSubject,
    policy: MemoryPolicy,
    unasked = false,
  ): Promise<MemoryEntry[]> {
    return this.withoutWithdrawn(
      orgId,
      subject,
      await this.ownAndAgent(orgId, subject, policy, unasked),
    );
  }

  /** `eligible` before the memories its owner's waiting corrections name are left out. */
  private async ownAndAgent(
    orgId: string,
    subject: RecallSubject,
    policy: MemoryPolicy,
    unasked: boolean,
  ): Promise<MemoryEntry[]> {
    const fromNothing = unasked && { fromNothing: true as const };
    // Replaced memories and other conversations' ones are never served, so they never use up the limit.
    const own = await this.store.list(orgId, {
      ownerId: subject.actorId,
      scopes: OWN_SCOPES,
      statuses: ['accepted'],
      current: true,
      sessionOf: subject.sessionId,
      ...fromNothing,
      limit: MAX_MEMORY_LIST,
    });
    const agent =
      policy.mode === 'agent' && subject.agentKey !== null
        ? await this.store.list(orgId, {
            agentKey: subject.agentKey,
            scopes: AGENT_SCOPES,
            statuses: ['accepted'],
            current: true,
            ...fromNothing,
            limit: MAX_MEMORY_LIST,
          })
        : [];
    return [...own, ...agent];
  }

  /** Memory v2 F: what `entries` keeps once the memories its owner's waiting corrections name are left out. */
  private async withoutWithdrawn(
    orgId: string,
    subject: RecallSubject,
    entries: MemoryEntry[],
  ): Promise<MemoryEntry[]> {
    if (!this.holdForPerson || entries.length === 0) return entries;
    const given = new Set(entries.map((entry) => entry.memoryId));
    // Every page: a correction still waits however many newer proposals came after it.
    const withdrawn = new Set<string>();
    let after: MemoryFilter['after'];
    for (;;) {
      const waiting = await this.store.list(orgId, {
        ownerId: subject.actorId,
        scopes: OWN_SCOPES,
        statuses: ['proposed'],
        ...(after && { after }),
        limit: MAX_MEMORY_LIST,
      });
      for (const entry of waiting) {
        const named = entry.currentHead ?? entry.replaces;
        if (typeof named !== 'string') continue;
        if (given.has(named)) {
          withdrawn.add(named);
          continue;
        }
        // The version its card names was replaced since (another correction accepted): it now corrects the successor.
        const target = await this.versionReplacedBy(entry);
        if (target === null) continue;
        // A walk that ran out names a retired version: the current one is not known, so none is served on a guess.
        if (!isCurrent(target)) {
          throw new MemoryCheckUnavailableError('version_walk');
        }
        withdrawn.add(target.memoryId);
      }
      const last = waiting[waiting.length - 1];
      if (waiting.length < MAX_MEMORY_LIST || last === undefined) break;
      after = { createdAt: last.createdAt, memoryId: last.memoryId };
    }
    return entries.filter((entry) => !withdrawn.has(entry.memoryId));
  }

  /**
   * The org's policy. One that cannot be read throws `MemoryCheckUnavailableError` (the read's error as its cause),
   * which the caller logs where it handles it: an outage is not "off".
   */
  async policy(orgId: string): Promise<MemoryPolicy> {
    try {
      return await this.settings.read(orgId);
    } catch (error) {
      throw new MemoryCheckUnavailableError(error);
    }
  }

  /** Whether the person turned their own memory off. One that cannot be read throws `MemoryCheckUnavailableError`. */
  private async personOff(orgId: string, userId: string): Promise<boolean> {
    if (this.choices === undefined) return false;
    try {
      return await this.choices.memoryOff(orgId, userId);
    } catch (error) {
      throw new MemoryCheckUnavailableError(error, userId);
    }
  }

  /** The viewer's own switch: whether their runs use and keep memories. */
  async ownChoice(viewer: MemoryViewer): Promise<{ remember: boolean }> {
    return { remember: !(await this.personOff(viewer.orgId, viewer.userId)) };
  }

  async setOwnChoice(
    viewer: MemoryViewer,
    remember: boolean,
  ): Promise<{ remember: boolean }> {
    if (this.choices === undefined) {
      throw new HarnessMemoryRefusedError(
        'MEMORY_WRITE_NOT_GRANTED',
        'Memory cannot be switched on this deployment',
      );
    }
    await this.choices.writeMemoryOff(viewer.orgId, viewer.userId, !remember);
    this.logger.info(
      'memory.choice_changed',
      harnessLogMeta('memory.choice_changed', {
        orgId: viewer.orgId,
        actorId: viewer.userId,
        requestId: viewer.requestId,
        remember,
      }),
    );
    return { remember };
  }

  /**
   * What a run admitted now may be given and may propose (decision 5),
   * checked with the sender's credential and never remembered. Undefined
   * when the policy grants nothing; any failure recalls nothing.
   */
  async admission(
    request: MemoryRecallRequest,
  ): Promise<MemoryAdmission | undefined> {
    const started = performance.now();
    const policy = await this.policy(request.orgId);
    if (policy.mode === 'off') return undefined;
    if (await this.personOff(request.orgId, request.actorId)) return undefined;
    const agentKey = request.agentKey ?? null;
    const subject = {
      actorId: request.actorId,
      agentKey,
      sessionId: request.sessionId ?? null,
    };
    let candidates: MemoryEntry[];
    try {
      candidates = recallCandidates(
        await this.eligible(request.orgId, subject, policy, true),
        subject,
        policy,
        request.query ?? '',
      );
    } catch (error) {
      this.logger.warn(
        'memory.recall_failed',
        harnessLogMeta('memory.recall_failed', {
          orgId: request.orgId,
          sessionId: request.sessionId,
          actorId: request.actorId,
          errorType: error instanceof Error ? error.name : typeof error,
          choice: 'recall_none',
        }),
      );
      candidates = [];
    }
    const passed = await this.passing(
      {
        orgId: request.orgId,
        userId: request.actorId,
        authorization: request.authorization,
      },
      candidates,
      request.sessionId,
    );
    const given = candidates.filter((entry) => passed.has(entry.memoryId));
    const recalled = given.map((entry) => ({
      memoryId: entry.memoryId,
      scope: entry.scope,
    }));
    // ADR-MEM-03: how often a request shares a word with what it is given, the measure an embedding ranker waits on.
    const matched = relevanceScores(
      given.slice(0, MAX_RECALLED_MEMORIES),
      request.query ?? '',
    ).size;
    const admission: MemoryAdmission = {
      recalled,
      writeScopes:
        request.unattended === true ? [] : writeScopes(policy, agentKey),
    };
    this.logger.info(
      'memory.recall_decided',
      harnessLogMeta('memory.recall_decided', {
        orgId: request.orgId,
        sessionId: request.sessionId,
        actorId: request.actorId,
        agentKey: request.agentKey,
        mode: policy.mode,
        candidates: candidates.length,
        recalled: recalled.length,
        matched,
        writeScopes: admission.writeScopes,
        unattended: request.unattended === true,
        ms: elapsedMs(started),
      }),
    );
    return admission;
  }

  /**
   * What `run` can look up now, of what `pick` takes from it: the one rule for a search and for a correction. The same
   * gates as recall, read live. `allowed`: before `pick` and the label check. Null: the run may look nothing up.
   */
  private async lookUp(
    orgId: string,
    run: HarnessRun,
    pin: MemoryPin | null,
    pick: (allowed: MemoryEntry[]) => MemoryEntry[],
  ): Promise<{
    allowed: number;
    matched: number;
    found: MemoryEntry[];
  } | null> {
    if (pin === null) return null;
    // Admitted while memory could not be checked: unavailable for the whole run, whatever the policy reads now.
    if (pin.unavailable === true)
      throw new MemoryCheckUnavailableError('admission');
    const policy = await this.policy(orgId);
    if (policy.mode === 'off') return null;
    if (await this.personOff(orgId, run.actorId)) return null;
    if (this.actors === undefined) {
      throw new HarnessUnavailableError('Memory search is not available here');
    }
    const owner = {
      actorId: run.actorId,
      agentKey: run.agentKey ?? null,
      sessionId: run.sessionId,
    };
    const allowed = await this.withoutPersonalWhereShared(
      run,
      currentRecallable(
        await this.eligible(orgId, owner, policy),
        owner,
        policy,
      ),
    );
    const matched = pick(allowed);
    let found: MemoryEntry[] = [];
    if (matched.length > 0) {
      const actor = await this.actors.authorize(orgId, run.actorId);
      if ('refused' in actor) return null;
      const passed = await this.passingOrFail(
        {
          orgId,
          userId: run.actorId,
          authorization: actor.authorization,
        },
        matched,
        run.sessionId,
      );
      found = matched.filter((entry) => passed.has(entry.memoryId));
    }
    return { allowed: allowed.length, matched: matched.length, found };
  }

  /**
   * A run's model looking a memory up (ADR-MEM-03 D3, `recall_memories`): the memories its pin would allow that
   * `query` matches, best first, at most `MAX_SEARCHED_MEMORIES`. The same gates as recall, read live: the org's
   * policy and the person's switch now, no personal memory in a shared conversation, and each label passing for the
   * run's person with a short-lived credential of theirs (a person who can no longer read a source no longer finds
   * what was learned from it). A run with no memory pin finds nothing.
   */
  async searchForRun(
    orgId: string,
    runId: string,
    query: string,
  ): Promise<RecalledMemory[]> {
    const started = performance.now();
    const subject = await this.runs.readClaimSubject(orgId, runId);
    if (subject === null) throw new HarnessNotFoundError();
    const run = subject.run;
    const looked = await this.lookUp(
      orgId,
      run,
      pinnedMemory(subject.pinned),
      (allowed) => searchOrder(allowed, query).slice(0, MAX_SEARCH_CANDIDATES),
    );
    if (looked === null) return [];
    const found = looked.found.slice(0, MAX_SEARCHED_MEMORIES);
    this.logger.info(
      'memory.search_served',
      harnessLogMeta('memory.search_served', {
        orgId,
        sessionId: run.sessionId,
        runId,
        candidates: looked.allowed,
        matched: looked.matched,
        served: found.length,
        ms: elapsedMs(started),
      }),
    );
    // Only a complete label passes, so every memory found has one.
    return found.flatMap((entry) =>
      entry.label === null
        ? []
        : [
            {
              memoryId: entry.memoryId,
              scope: entry.scope,
              kind: entry.kind,
              content: entry.content,
              label: entry.label,
              ...saidOf(entry),
            },
          ],
    );
  }

  /**
   * The run's pinned memories as the worker renders them: those still
   * accepted and still the actor's (or the agent's), in pin order. A memory
   * deleted or narrowed since admission is not served; the policy turned off
   * since serves none. Each label is checked again for the run's person as
   * they are now (`passingNow`), so a source lost since admission is not
   * served; a check that cannot run throws `HarnessUnavailableError`. `known`: the after-turn pass's list of what the
   * person has that it must not propose again, never served: what was pinned plus what a waiting correction withdrew
   * at admission, and the withdrawal scan is not read.
   */
  async recallForRun(
    orgId: string,
    runId: string,
    { known = false }: { known?: boolean } = {},
  ): Promise<RecalledMemory[]> {
    const subject = await this.runs.readClaimSubject(orgId, runId);
    if (subject === null) throw new HarnessNotFoundError();
    const pin = pinnedMemory(subject.pinned);
    if (pin?.unavailable === true)
      throw new MemoryCheckUnavailableError('admission');
    if (pin === null || (pin.recalled.length === 0 && !known)) return [];
    const policy = await this.policy(orgId);
    if (policy.mode === 'off') return [];
    const run = subject.run;
    if (await this.personOff(orgId, run.actorId)) return [];
    const owner = {
      actorId: run.actorId,
      agentKey: run.agentKey ?? null,
      sessionId: run.sessionId,
    };
    const byId = new Map(
      (await this.store.byIds(orgId, pin.recalled)).map((entry) => [
        entry.memoryId,
        entry,
      ]),
    );
    const candidates: MemoryEntry[] = [];
    for (const memoryId of pin.recalled) {
      const entry = byId.get(memoryId);
      if (
        entry?.status !== 'accepted' ||
        entry.label?.complete !== true ||
        // One with sources is only looked up; a run admitted before that rule may still have it pinned.
        !learnedFromNothing(entry) ||
        // Replaced by a correction accepted since this run was admitted (FIX-R2 C2).
        !isCurrent(entry) ||
        !recallableFor(entry, owner, policy)
      ) {
        continue;
      }
      candidates.push(entry);
    }
    if (known) {
      // A memory withdrawn at admission was never pinned, yet the person has it: the after-turn pass must still know it,
      // or it proposes the fact again as a new card.
      const pinnedIds = new Set(candidates.map((entry) => entry.memoryId));
      for (const entry of await this.ownAndAgent(orgId, owner, policy, true)) {
        if (
          pinnedIds.has(entry.memoryId) ||
          entry.label?.complete !== true ||
          !recallableFor(entry, owner, policy)
        )
          continue;
        candidates.push(entry);
      }
    }
    // A run in a shared conversation is never served personal memory, whatever its pin names.
    const givable = await this.withoutPersonalWhereShared(
      run,
      // A pin taken before its owner's correction was proposed does not keep serving it (memory v2 F).
      known
        ? candidates
        : await this.withoutWithdrawn(orgId, owner, candidates),
    );
    const { passed, check } = await this.passingNow(orgId, run, givable);
    const served: RecalledMemory[] = [];
    for (const entry of givable) {
      if (!passed.has(entry.memoryId) || entry.label === null) continue;
      served.push({
        memoryId: entry.memoryId,
        scope: entry.scope,
        kind: entry.kind,
        content: entry.content,
        label: entry.label,
        ...saidOf(entry),
      });
    }
    this.logger.info(
      'memory.recall_served',
      harnessLogMeta('memory.recall_served', {
        orgId,
        sessionId: run.sessionId,
        runId,
        pinned: pin.recalled.length,
        served: served.length,
        withheld: candidates.length - served.length,
        check,
      }),
    );
    return served;
  }

  /** A run's model proposes a memory (decision 7): stored pending until the run ends. */
  async propose(
    orgId: string,
    runId: string,
    proposal: MemoryProposal,
  ): Promise<{
    memoryId: string;
    status: MemoryEntry['status'];
    created: boolean;
  }> {
    const subject = await this.runs.readClaimSubject(orgId, runId);
    if (subject === null) throw new HarnessNotFoundError();
    const run = subject.run;
    const pin = pinnedMemory(subject.pinned);
    const content = memoryContent(proposal.content);
    if (
      content === null ||
      !isMemoryKind(proposal.kind) ||
      !isMemoryScope(proposal.scope)
    ) {
      throw this.refused(
        run,
        'MEMORY_INVALID',
        'A memory is 1 to 500 characters of text, a kind and a scope',
      );
    }
    const scope = proposal.scope;
    if (
      !pin?.writeScopes.includes(scope) ||
      // A switch that cannot be read keeps the proposal pending: settlement decides once it can be read.
      (await this.personOff(orgId, run.actorId).catch((error: unknown) => {
        if (error instanceof MemoryCheckUnavailableError) return false;
        throw error;
      }))
    ) {
      throw this.refused(
        run,
        'MEMORY_WRITE_NOT_GRANTED',
        'This run may not keep memories in that scope',
      );
    }
    if (scope === 'agent' && run.agentKey === undefined) {
      throw this.refused(
        run,
        'MEMORY_WRITE_NOT_GRANTED',
        'Only an agent run keeps agent memories',
      );
    }
    // A child's proposals are its turn's (DEEPROUTE2): they settle with the root run's label, which joins the
    // child's own. Settled at the child's end, which has no transcript and so no label, they were held for review
    // and never recalled (an engine asked to remember during a hand-off).
    const turnRunId = await this.turnRunId(run);
    const replaces = await this.replaced(
      run,
      turnRunId,
      pin,
      scope,
      proposal.replaces,
    );
    const memoryId = proposedMemoryId({
      orgId,
      runId: turnRunId,
      scope,
      kind: proposal.kind,
      content,
    });
    const existing = await this.store.get(orgId, memoryId);
    if (existing !== null) {
      return { memoryId, status: existing.status, created: false };
    }
    const made = await this.store.list(orgId, {
      runId: turnRunId,
      limit: MAX_PROPOSALS_PER_RUN,
    });
    if (made.length >= MAX_PROPOSALS_PER_RUN) {
      throw this.refused(
        run,
        'MEMORY_LIMIT',
        `A run keeps at most ${String(MAX_PROPOSALS_PER_RUN)} memories`,
      );
    }
    const now = this.now();
    const { memory, created } = await this.store.propose({
      memoryId,
      orgId,
      scope,
      ownerId: run.actorId,
      agentKey: run.agentKey ?? null,
      sessionId: run.sessionId,
      runId: turnRunId,
      origin: 'model',
      kind: proposal.kind,
      content,
      status: 'pending',
      label: null,
      createdAt: now,
      updatedAt: now,
      reviewedBy: null,
      reviewedAt: null,
      replaces,
      supersededBy: null,
    });
    this.logger.info(
      'memory.proposed',
      harnessLogMeta('memory.proposed', {
        orgId,
        sessionId: run.sessionId,
        runId,
        ...(turnRunId !== runId ? { turnRunId } : {}),
        memoryId,
        scope,
        kind: memory.kind,
        created,
        replaces,
      }),
    );
    return { memoryId, status: memory.status, created };
  }

  /**
   * What a correction replaces (FIX-R2 C2): a memory the run was given (its
   * pin names it) or could only look up (it has sources), still the actor's
   * or the agent's, in the same scope. A run correcting its own proposal, not yet settled, withdraws that
   * proposal instead: it never became a memory, so there is nothing to keep.
   */
  /**
   * What `run`'s turn kept, for the chat's "Saved to your memories" (ADR-MEM-03 D2): from any source and any run of
   * the turn (`remember`, `code_task`'s items, an engine child, ADR-MEM-02's pass). `settling` counts proposals the
   * run's ending has not settled yet; discarded ones are deleted at settlement and never counted.
   */
  async savedInTurn(run: HarnessRun): Promise<TurnMemories> {
    const turnRunId = await this.turnRunId(run);
    const made = await this.store.list(run.orgId, {
      runId: turnRunId,
      limit: MAX_MEMORY_LIST,
    });
    const counted: TurnMemories = { saved: 0, waiting: 0, settling: 0 };
    for (const entry of made) {
      if (entry.status === 'accepted') counted.saved += 1;
      else if (entry.status === 'proposed') counted.waiting += 1;
      else counted.settling += 1;
    }
    return counted;
  }

  /** The root run of `run`'s turn: itself, or the run its chain of parents starts from. */
  /**
   * What the run's turn has proposed so far, from any of its runs (a hand-off's engine child included, which
   * proposes as its turn): a later pass in the turn is shown them as known and drops an exact repeat (ADR-MEM-02).
   */
  async proposedInTurn(
    orgId: string,
    runId: string,
  ): Promise<
    Array<Pick<MemoryEntry, 'memoryId' | 'scope' | 'kind' | 'content'>>
  > {
    const subject = await this.runs.readClaimSubject(orgId, runId);
    if (subject === null) throw new HarnessNotFoundError();
    const turnRunId = await this.turnRunId(subject.run);
    const made = await this.store.list(orgId, {
      runId: turnRunId,
      limit: MAX_PROPOSALS_PER_RUN,
    });
    return made.map((entry) => ({
      memoryId: entry.memoryId,
      scope: entry.scope,
      kind: entry.kind,
      content: entry.content,
    }));
  }

  private async turnRunId(run: HarnessRun): Promise<string> {
    return (await this.turnRun(run)).runId;
  }

  /** The run `run`'s turn was admitted as; `run` is null when it can't be read any more. */
  private async turnRun(
    run: HarnessRun,
  ): Promise<{ runId: string; run: HarnessRun | null }> {
    let current = run;
    for (let depth = 0; depth < CHILD_MAX_DEPTH; depth += 1) {
      const parent = childOf(current);
      if (parent === null) break;
      const subject = await this.runs.readClaimSubject(
        current.orgId,
        parent.runId,
      );
      if (subject === null) return { runId: parent.runId, run: null };
      current = subject.run;
    }
    return { runId: current.runId, run: current };
  }

  /**
   * Whether `run`'s conversation is shared for memory (`memoryPin`), by what its turn's admission decided or as the
   * conversation is now: it may have been opened since. A state that can't be read is an error, never "not shared".
   */
  private async inSharedChat(run: HarnessRun): Promise<boolean> {
    if (run.sessionRole !== undefined) return true;
    const { run: turn } = await this.turnRun(run);
    if (
      turn !== null &&
      (turn.sessionRole !== undefined ||
        pinsHistory(turn) ||
        turn.requires?.features.includes(ANSWERS_ONLY_HISTORY_FEATURE) === true)
    ) {
      return true;
    }
    const now =
      turn === null
        ? null
        : await this.chats
            ?.readByOthers(run.orgId, run.sessionId)
            .catch(() => null);
    if (now === null || now === undefined) {
      throw new HarnessUnavailableError(
        'Who reads this conversation cannot be checked now',
      );
    }
    return now;
  }

  /** `entries` as `run` may be served them: none of its person's own where others read its conversation. */
  private async withoutPersonalWhereShared(
    run: HarnessRun,
    entries: MemoryEntry[],
  ): Promise<MemoryEntry[]> {
    return entries.some((entry) => entry.scope === 'user') &&
      (await this.inSharedChat(run))
      ? entries.filter((entry) => entry.scope !== 'user')
      : entries;
  }

  /**
   * Whether `run`'s person may forget `entry` from that run (ADR-MEM-04 D3): their own, of a scope they own, and one
   * the run could be given. A shared conversation is never given its person's own memories, so from one only this
   * conversation's; a conversation memory only from its own conversation. An agent's memory never.
   */
  private async forgettableBy(
    entry: MemoryEntry,
    run: HarnessRun,
  ): Promise<boolean> {
    if (entry.ownerId !== run.actorId) return false;
    if (entry.scope === 'session') return entry.sessionId === run.sessionId;
    return entry.scope === 'user' && !(await this.inSharedChat(run));
  }

  private async replaced(
    run: HarnessRun,
    turnRunId: string,
    pin: MemoryPin | null,
    scope: MemoryScope,
    replaces: unknown,
  ): Promise<string | null> {
    if (replaces === undefined || replaces === null) return null;
    if (
      typeof replaces !== 'string' ||
      replaces.length === 0 ||
      replaces.length > MAX_MEMORY_ID_CHARS
    ) {
      throw this.refused(
        run,
        'MEMORY_INVALID',
        '`replaces` is the id of a memory',
      );
    }
    const entry = await this.store.get(run.orgId, replaces);
    const unknown = (): HarnessMemoryRefusedError =>
      this.refused(
        run,
        'MEMORY_REPLACE_UNKNOWN',
        'A correction replaces a memory this run was given or can look up, in the same scope',
      );
    if (
      entry !== null &&
      entry.scope === scope &&
      ownedLike(entry, run) &&
      entry.runId === turnRunId &&
      entry.status === 'pending'
    ) {
      if (
        !(await this.store.delete(run.orgId, entry.memoryId, {
          statuses: ['pending'],
        }))
      ) {
        // Its person decided it meanwhile: accepted, it is a memory this run was not given.
        throw unknown();
      }
      // The withdrawn proposal may itself have corrected a memory the run was given; the new one inherits that, or the
      // old memory would stay recallable beside the latest correction.
      return entry.replaces ?? null;
    }
    if (pin?.recalled.includes(replaces) === true) {
      if (
        entry?.status !== 'accepted' ||
        entry.scope !== scope ||
        !ownedLike(entry, run)
      ) {
        throw unknown();
      }
      return replaces;
    }
    // Where runs cannot search, only the pin gives a run a memory's id.
    if (!this.searchable) throw unknown();
    // Every memory of the scope is checked, not the named one alone: whether the check can run never depends on the id.
    const looked = await this.lookUp(run.orgId, run, pin, (allowed) =>
      allowed.filter((candidate) => candidate.scope === scope),
    );
    if (looked?.found.some((found) => found.memoryId === replaces) !== true) {
      throw unknown();
    }
    return replaces;
  }

  /**
   * Accepts `entry`. A correction retires the memory it replaces in the same write (that one stays for audit and
   * erasure only), and only while that memory is still current with the status given: two corrections of one memory
   * never both become current, and a write that fails changes neither. `replaced_changed`: it was replaced, deleted or
   * sent back to review meanwhile. Null: `entry` was decided meanwhile. Nothing was written for either.
   */
  private async accept(
    entry: MemoryEntry,
    change: MemoryChange,
    replaces: Pick<MemoryEntry, 'memoryId' | 'status'> | null,
  ): Promise<MemoryEntry | 'replaced_changed' | null> {
    const accepted = { ...change, status: 'accepted' as const };
    const { orgId, memoryId, status } = entry;
    // Held or released since it was read, it is decided from a card that showed another version (or none).
    const held = heldOf(entry);
    if (replaces === null) {
      // A correction may have retired it while it waited (`currentVersionOf`); accepted then, it would only seem kept.
      return this.store.update(orgId, memoryId, accepted, {
        status,
        current: true,
        held,
      });
    }
    const updated = await this.store.updateCorrection(
      orgId,
      memoryId,
      accepted,
      { status, held },
      { memoryId: replaces.memoryId, retire: true, status: replaces.status },
    );
    if (updated !== null) {
      this.logger.info(
        'memory.superseded',
        harnessLogMeta('memory.superseded', {
          orgId,
          sessionId: entry.sessionId ?? undefined,
          runId: entry.runId ?? undefined,
          memoryId: replaces.memoryId,
          supersededBy: memoryId,
          found: updated !== 'replaced_changed',
        }),
      );
    }
    return updated;
  }

  /**
   * A correction of a memory that changed meanwhile is not accepted: it waits for its owner (`target_changed`), naming
   * the version current now, so it never sits current beside that version. `settled`: what its run's end says of it.
   */
  private async holdForChangedTarget(
    correction: MemoryEntry,
    now: number,
    settled?: Pick<MemoryChange, 'label' | 'unnamedReads' | 'replaces'>,
  ): Promise<MemoryEntry | null> {
    return this.store.update(
      correction.orgId,
      correction.memoryId,
      {
        status: 'proposed',
        settleReason: 'target_changed',
        currentHead:
          (await this.versionReplacedBy(correction))?.memoryId ?? null,
        ...settled,
        updatedAt: now,
      },
      // Only over the review state it read: a hold written since names a newer version than this one may.
      { status: correction.status, current: true, held: heldOf(correction) },
    );
  }

  /**
   * The current version of `memoryId`, following the corrections that replaced it; null when it is gone. One sent back
   * to review is not current itself: the version it would replace is, and only when that is gone does it stand for
   * the fact. Taking it for none would let the correction and it both be accepted, two current versions of one fact.
   */
  private async currentVersionOf(
    orgId: string,
    memoryId: string | null | undefined,
    hops = MAX_VERSION_HOPS,
  ): Promise<MemoryEntry | null> {
    if (memoryId === null || memoryId === undefined || hops === 0) return null;
    const entry = await this.store.get(orgId, memoryId);
    if (entry === null) return null;
    if (!isCurrent(entry)) {
      // A lineage longer than the walk is not a deleted memory: the furthest version read stands for it. Retiring that
      // one fails (it is not current), so the correction is held again from there and nothing is kept beside the
      // version that is current.
      if (hops === 1) return entry;
      return this.currentVersionOf(orgId, entry.supersededBy, hops - 1);
    }
    if (entry.status === 'accepted') return entry;
    return (await this.versionReplacedBy(entry, hops - 1)) ?? entry;
  }

  /**
   * The version a held correction would replace now. Not the one its card names (replaced or deleted since): it is
   * held again naming the current one, and the caller gets `MEMORY_CHANGED`, so nothing is decided from a stale card.
   */
  private async heldTarget(
    correction: MemoryEntry,
    now: number,
  ): Promise<MemoryEntry | null> {
    const target = await this.versionReplacedBy(correction);
    if ((target?.memoryId ?? null) !== (correction.currentHead ?? null)) {
      await this.holdForChangedTarget(correction, now);
      throw memoryChanged();
    }
    return target;
  }

  /** The version `correction` would replace now: of the one its card names or, that one gone, of what it corrected. */
  private async versionReplacedBy(
    correction: MemoryEntry,
    hops = MAX_VERSION_HOPS,
  ): Promise<MemoryEntry | null> {
    const { orgId, currentHead, replaces } = correction;
    return (
      (await this.currentVersionOf(orgId, currentHead, hops)) ??
      (await this.currentVersionOf(orgId, replaces, hops))
    );
  }

  /**
   * The run ended with its turn label (decision 2): its pending memories
   * settle by the policy. A policy or switch that cannot be read leaves them pending.
   * Settling twice changes nothing (only pending ones move). `null`: the run
   * ended with no label (H2), which decision 3 treats as incomplete. A
   * person who turned their memory off while the run went on keeps none.
   */
  async settleRun(run: HarnessRun, ownLabel: TurnLabel | null): Promise<void> {
    // A run whose host pinned its earlier turns: what it remembers can carry them, which its own label leaves out.
    const label = earlierRunLabel(run, ownLabel);
    const pending = await this.store.list(run.orgId, {
      runId: run.runId,
      statuses: ['pending'],
      limit: MAX_PROPOSALS_PER_RUN,
    });
    if (pending.length === 0) return;
    // Either read failing throws before anything moves: every proposal stays pending for the sweep to settle.
    const policy = await this.policy(run.orgId);
    const off = await this.personOff(run.orgId, run.actorId);
    const counts = {
      accepted: 0,
      proposed: 0,
      discarded: 0,
      buried: 0,
      targetChanged: 0,
    };
    // Only of a complete label: an incomplete one already says that something is not known.
    const unnamedReads =
      !off && label?.complete === true
        ? await this.unnamedReads(run, label.sources.length === 0)
        : undefined;
    const now = this.now();
    const accepted: MemoryEntry[] = [];
    const tombstoneIds = new Map(
      pending.map((entry) => [entry.memoryId, tombstoneIdOf(entry)]),
    );
    const buried = await this.store.buried(
      run.orgId,
      [...tombstoneIds.values()].filter((id): id is string => id !== null),
    );
    const repeated = off
      ? new Map<string, string>()
      : await this.sourcedByKey(run, tombstoneIds);
    for (const entry of pending) {
      let decided = off ? 'discarded' : settlement(entry.scope, label, policy);
      if (decided === 'accepted' && this.holdForPerson) decided = 'proposed';
      // ADR-MEM-03 D4: what the person deleted is never kept again on its own; they see it and decide.
      const tombstoneId = tombstoneIds.get(entry.memoryId) ?? null;
      if (
        decided === 'accepted' &&
        tombstoneId !== null &&
        buried.has(tombstoneId)
      ) {
        decided = 'proposed';
        counts.buried += 1;
      }
      if (decided === 'discarded') {
        const pendingOnly = { statuses: ['pending'] as const };
        if (await this.store.delete(run.orgId, entry.memoryId, pendingOnly)) {
          counts.discarded += 1;
        }
        continue;
      }
      // The same fact said again takes the older one's place, so it is not kept twice.
      const repeats =
        tombstoneId === null ? undefined : repeated.get(tombstoneId);
      const replaces = entry.replaces ?? repeats ?? null;
      const labelled = {
        label,
        ...(unnamedReads !== undefined ? { unnamedReads } : {}),
        ...(replaces !== null ? { replaces } : {}),
      };
      const change = { ...labelled, updatedAt: now };
      const updated =
        decided === 'accepted'
          ? await this.accept(
              entry,
              change,
              replaces === null
                ? null
                : { memoryId: replaces, status: 'accepted' },
            )
          : await this.store.update(
              run.orgId,
              entry.memoryId,
              { ...change, status: decided },
              'pending',
            );
      if (updated === 'replaced_changed') {
        const held = await this.holdForChangedTarget(
          { ...entry, replaces },
          now,
          labelled,
        );
        if (held === null) continue;
        counts.proposed += 1;
        counts.targetChanged += 1;
        continue;
      }
      if (updated !== null) counts[decided] += 1;
      if (updated?.status === 'accepted') {
        accepted.push(updated);
        // Its place is taken: the same fact twice in one turn is not a memory that changed meanwhile.
        if (tombstoneId !== null) repeated.delete(tombstoneId);
      }
    }
    await this.holdBuriedSince(run.orgId, accepted, tombstoneIds, now, counts);
    const event =
      label === null ? 'memory.settled_unlabelled' : 'memory.settled';
    this.logger.info(
      event,
      harnessLogMeta(event, {
        orgId: run.orgId,
        sessionId: run.sessionId,
        runId: run.runId,
        labelComplete: label?.complete ?? false,
        labelIntegrity: label?.integrity ?? 'unknown',
        review: policy.review,
        ...counts,
      }),
    );
  }

  /** What the run's memories say of reads their label does not name; undefined, not known, when it cannot be read. */
  private async unnamedReads(
    run: HarnessRun,
    namesNothing: boolean,
  ): Promise<boolean | undefined> {
    try {
      return await this.journal?.unnamedReads?.(
        run.orgId,
        run.sessionId,
        run.runId,
        namesNothing,
      );
    } catch (error) {
      this.logger.warn(
        'memory.reads_unknown',
        harnessLogMeta('memory.reads_unknown', {
          orgId: run.orgId,
          sessionId: run.sessionId,
          runId: run.runId,
          errorType: error instanceof Error ? error.name : typeof error,
          choice: 'not_known',
        }),
      );
      return undefined;
    }
  }

  /**
   * ADR-MEM-03 D4: a delete that buried its fact after the read above would otherwise see the fact kept again. A
   * delete buries before it deletes, so one whose bury this second read misses began after these were accepted: the
   * person deleted it later, as they may any memory. What was buried meanwhile goes back to the person to decide.
   */
  private async holdBuriedSince(
    orgId: string,
    accepted: MemoryEntry[],
    tombstoneIds: ReadonlyMap<string, string | null>,
    now: number,
    counts: { accepted: number; proposed: number; buried: number },
  ): Promise<void> {
    const ids = accepted
      .map((entry) => tombstoneIds.get(entry.memoryId) ?? null)
      .filter((id): id is string => id !== null);
    if (ids.length === 0) return;
    const buried = await this.store.buried(orgId, ids);
    for (const entry of accepted) {
      const tombstoneId = tombstoneIds.get(entry.memoryId) ?? null;
      if (tombstoneId === null || !buried.has(tombstoneId)) continue;
      const change = { status: 'proposed' as const, updatedAt: now };
      const replaces = entry.replaces ?? null;
      // A correction that goes back to the person gives the memory it retired back too.
      const held =
        replaces === null
          ? await this.store.update(orgId, entry.memoryId, change, 'accepted')
          : await this.store.updateCorrection(
              orgId,
              entry.memoryId,
              change,
              'accepted',
              { memoryId: replaces, retire: false },
            );
      if (held === null) continue;
      counts.accepted -= 1;
      counts.proposed += 1;
      counts.buried += 1;
    }
  }

  /**
   * The person's kept memories with sources, by the key an exact repeat shares (`tombstoneIdOf`: owner, scope,
   * conversation, words). A run is not given these, so neither it nor the pass after its turn (ADR-MEM-02) can know
   * that a fact it proposes is one of them.
   */
  private async sourcedByKey(
    run: HarnessRun,
    proposed: ReadonlyMap<string, string | null>,
  ): Promise<Map<string, string>> {
    const found = new Map<string, string>();
    if ([...proposed.values()].every((key) => key === null)) return found;
    const kept = await this.store.list(run.orgId, {
      ownerId: run.actorId,
      scopes: OWN_SCOPES,
      statuses: ['accepted'],
      limit: MAX_MEMORY_LIST,
    });
    for (const entry of kept) {
      const key = tombstoneIdOf(entry);
      if (
        key !== null &&
        isCurrent(entry) &&
        !learnedFromNothing(entry) &&
        !found.has(key)
      ) {
        found.set(key, entry.memoryId);
      }
    }
    return found;
  }

  /**
   * The sweeper's backstop for settlements a run's ending missed (the
   * process died between the commit and its listener): runs that ended with
   * proposals still pending settle with their stored label. Proposals of a
   * running run wait for its end. Answers how many runs settled.
   *
   * The batch is shared between orgs: first one run of each org due, in turn, then more of each as room is left. An
   * org whose memory policy, or a person whose switch, cannot be read is deferred (one warning per tick) and backed
   * off, and the batch is filled again without them: their runs never leave the queue while they cannot be read, and
   * would otherwise fill every batch.
   */
  async settleDue(limit: number): Promise<number> {
    const now = this.now();
    const waitingOrgs = new Set(
      [...this.settleBackoff]
        .filter(([key, wait]) => wait.until > now && !key.includes('\u0000'))
        .map(([key]) => key),
    );
    const deferred = new Map<string, number>();
    const tried: PendingRun[] = [];
    const looked = new Set<string>();
    // Orgs that may have more runs due: those whose share the last pass filled.
    let withWork = 0;
    let settled = 0;
    let budget = limit;
    for (let pass = 0; pass < SETTLE_PASSES && budget > 0; pass += 1) {
      // One run of each org first; then what is left of the batch, shared by the orgs that may have more.
      const share =
        pass === 0 ? 1 : Math.max(1, Math.ceil(budget / Math.max(1, withWork)));
      const due = await this.store.pendingRuns(now - SETTLE_GRACE_MS, limit, {
        perOrg: share,
        skipOrgs: [
          ...waitingOrgs,
          ...[...deferred.keys()].filter((key) => !key.includes('\u0000')),
        ],
        skipRuns: tried,
        // A person backing off, or deferred in this tick, is left out before each org's share is taken.
        skipOwners: [
          ...[...this.settleBackoff]
            .filter(([key, wait]) => wait.until > now && key.includes('\u0000'))
            .map(([key]) => key),
          ...[...deferred.keys()].filter((key) => key.includes('\u0000')),
        ].map(ownerOf),
      });
      // Never the same run twice in a tick, whatever the store answered.
      const fresh = due.filter(
        (run) => !looked.has(`${run.orgId}\u0000${run.runId}`),
      );
      if (fresh.length === 0) break;
      for (const pending of inTurnByOrg(fresh)) {
        if (budget === 0) break;
        if (deferred.has(pending.orgId)) continue;
        tried.push(pending);
        looked.add(`${pending.orgId}\u0000${pending.runId}`);
        const outcome = await this.settleOneDue(pending, now);
        if (outcome.waiting === true) continue;
        if (outcome.deferred !== undefined) {
          deferred.set(
            outcome.deferred,
            (deferred.get(outcome.deferred) ?? 0) + 1,
          );
          continue;
        }
        budget -= 1;
        if (outcome.settled) settled += 1;
      }
      const fetched = new Map<string, number>();
      for (const run of due)
        fetched.set(run.orgId, (fetched.get(run.orgId) ?? 0) + 1);
      withWork = [...fetched].filter(
        ([orgId, count]) => count >= share && !deferred.has(orgId),
      ).length;
    }
    for (const [key, runs] of deferred) this.deferSettling(key, runs, now);
    return settled;
  }

  /** One due run: settled, still running, or deferred under the back-off key of the read that failed. */
  private async settleOneDue(
    pending: PendingRun,
    now: number,
  ): Promise<{ settled: boolean; deferred?: string; waiting?: true }> {
    try {
      return await forEnumeratedOrg(
        pending.orgId,
        'agent-harness.memory-settle',
        async () => {
          const ending = await this.runs.readEnding(
            pending.orgId,
            pending.runId,
          );
          if (ending === null) return { settled: false };
          const person = personKey(pending.orgId, ending.run.actorId);
          // Still backing off: left alone, without another read or warning.
          if ((this.settleBackoff.get(person)?.until ?? 0) > now) {
            return { settled: false, waiting: true };
          }
          await this.settleRun(ending.run, ending.label);
          this.settleBackoff.delete(pending.orgId);
          this.settleBackoff.delete(person);
          return { settled: true };
        },
      );
    } catch (error) {
      if (error instanceof MemoryCheckUnavailableError) {
        return {
          settled: false,
          deferred:
            error.userId === undefined
              ? pending.orgId
              : personKey(pending.orgId, error.userId),
        };
      }
      this.logger.warn(
        'memory.settle_failed',
        harnessLogMeta('memory.settle_failed', {
          orgId: pending.orgId,
          runId: pending.runId,
          errorType: error instanceof Error ? error.name : typeof error,
          choice: 'left_pending',
        }),
      );
      return { settled: false };
    }
  }

  /** Backs `key` off (doubling per miss, capped, jittered) and says so once for this tick. */
  private deferSettling(key: string, runs: number, now: number): void {
    const misses = (this.settleBackoff.get(key)?.misses ?? 0) + 1;
    const backoffMs = Math.round(
      Math.min(SETTLE_BACKOFF_MAX_MS, SETTLE_BACKOFF_MS * 2 ** (misses - 1)) *
        (1 + SETTLE_BACKOFF_JITTER * this.random()),
    );
    this.settleBackoff.set(key, { until: now + backoffMs, misses });
    const [orgId, actorId] = key.split('\u0000');
    this.logger.warn(
      'memory.settle_deferred',
      harnessLogMeta('memory.settle_deferred', {
        orgId,
        ...(actorId !== undefined ? { actorId } : {}),
        runs,
        backoffMs,
        choice: 'left_pending',
      }),
    );
  }

  /** A run-ending listener: a failure is logged and never reaches the run's ending. */
  settleQuietly(run: HarnessRun, label: TurnLabel | null): void {
    this.settleRun(run, label).catch((error: unknown) => {
      this.logger.warn(
        'memory.settle_failed',
        harnessLogMeta('memory.settle_failed', {
          orgId: run.orgId,
          sessionId: run.sessionId,
          runId: run.runId,
          errorType: error instanceof Error ? error.name : typeof error,
          choice: 'left_pending',
        }),
      );
    });
  }

  /**
   * The viewer's own memories (user and session scope) they may see: those
   * whose label passes with their credential, and their own pending or
   * proposed ones of unknown provenance, which only they can review.
   */
  async listOwn(
    viewer: MemoryViewer,
    statuses?: readonly MemoryEntry['status'][],
  ): Promise<MemoryView[]> {
    const entries = await this.store.list(viewer.orgId, {
      ownerId: viewer.userId,
      scopes: OWN_SCOPES,
      ...(statuses !== undefined ? { statuses } : {}),
      current: true,
      limit: MAX_MEMORY_LIST,
    });
    const visible = await this.visibleOwn(viewer, entries);
    return entries
      .filter((entry) => isCurrent(entry) && visible.has(entry.memoryId))
      .map(memoryView);
  }

  async editOwn(
    viewer: MemoryViewer,
    memoryId: string,
    content: unknown,
    expectedCurrentMemoryId?: string | null,
  ): Promise<MemoryView> {
    const entry = await this.ownVisible(viewer, memoryId);
    requireShownVersion(entry, expectedCurrentMemoryId);
    const text = memoryContent(content);
    if (text === null) {
      throw new HarnessMemoryRefusedError(
        'MEMORY_INVALID',
        'A memory is 1 to 500 characters of text',
      );
    }
    const now = this.now();
    const held = entry.settleReason === 'target_changed';
    if (held) await this.heldTarget(entry, now);
    // Checked in the write: the card checked above is still what is stored (not replaced, decided or held again).
    const updated = await this.store.update(
      viewer.orgId,
      memoryId,
      { content: text, origin: 'user', updatedAt: now },
      { status: entry.status, current: true, held: heldOf(entry) },
    );
    if (updated === null) {
      // Replaced, decided or held again since it was read; the edit would land on a card no one checked.
      if ((await this.store.get(viewer.orgId, memoryId)) !== null) {
        throw memoryChanged();
      }
      throw memoryNotFound();
    }
    this.logGovernance('memory.edited', viewer, entry);
    if (!held) return memoryView(updated);
    // The version it names may have been replaced after the check above: held again, it names the one current now.
    const target = (await this.versionReplacedBy(updated))?.memoryId ?? null;
    if (target === (updated.currentHead ?? null)) return memoryView(updated);
    const rehold = await this.holdForChangedTarget(updated, now);
    if (rehold === null) throw memoryChanged();
    return memoryView(rehold);
  }

  /**
   * Whether `run` may ask its person to forget `memoryId` (ADR-MEM-04 D1): their own memory, of their own scopes, in
   * a scope the run could be given (a shared conversation: this conversation's only). Asked before the card, so a
   * call that can't succeed is refused without asking anyone. Answers the memory's id and scope, never its words.
   */
  async forgettableForRun(
    orgId: string,
    runId: string,
    memoryId: string,
  ): Promise<{ memoryId: string; scope: MemoryScope }> {
    const { run } = await this.forgetting(orgId, runId);
    const entry = await this.store.get(orgId, memoryId);
    if (entry === null || !(await this.forgettableBy(entry, run)))
      throw memoryNotFound();
    return { memoryId: entry.memoryId, scope: entry.scope };
  }

  /**
   * Forgets `memoryId` for `run`'s person (ADR-MEM-04 D3), only on their own approval of exactly this call journaled
   * in the run: never an approver for them, a held grant or an org rule. As the Memories page deletes: buried
   * before and after the delete, so a racing acceptance still leaves the fact buried. Already gone answers `gone`.
   */
  async forgetForRun(
    orgId: string,
    runId: string,
    memoryId: string,
    request: Omit<ApprovedCallRequest, 'toolId' | 'arguments'>,
  ): Promise<ForgetOutcome> {
    const { run, journal } = await this.forgetting(orgId, runId);
    const why = ownApprovalProblem(
      await journal.runEvents(orgId, runId),
      run,
      {
        ...request,
        toolId: FORGET_MEMORY_TOOL_ID,
        arguments: { memory_id: memoryId },
      },
      FORGET_MEMORY_TOOL_ID,
    );
    if (why !== null) {
      throw new HarnessMemoryRefusedError(
        'MEMORY_FORGET_NOT_APPROVED',
        `This forget was not approved as asked (${why})`,
      );
    }
    const entry = await this.deleteBuried(orgId, memoryId, (found) =>
      this.forgettableBy(found, run),
    );
    if (entry === null) {
      this.logForgotten(run, null, 'gone');
      return { forgotten: false, reason: 'gone' };
    }
    this.logForgotten(run, entry.scope, 'forgotten');
    return { forgotten: true };
  }

  private async forgetting(
    orgId: string,
    runId: string,
  ): Promise<{
    run: HarnessRun;
    journal: NonNullable<MemoryServiceOptions['journal']>;
  }> {
    const journal = this.journal;
    if (journal === undefined) {
      throw new HarnessUnavailableError(
        'Forgetting memories is not available here',
      );
    }
    const subject = await this.runs.readClaimSubject(orgId, runId);
    if (subject === null) throw new HarnessNotFoundError();
    const run = subject.run;
    // As `propose`: a run may forget only where it may keep (its pin grants the person's own scopes), while memory is on.
    const writes = pinnedMemory(subject.pinned)?.writeScopes ?? [];
    if (
      !writes.some((scope) => OWN_SCOPES.includes(scope)) ||
      (await this.policy(orgId)).mode === 'off' ||
      (await this.personOff(orgId, run.actorId))
    ) {
      throw this.refused(
        run,
        'MEMORY_WRITE_NOT_GRANTED',
        'This run may not change memories',
      );
    }
    return { run, journal };
  }

  private logForgotten(
    run: HarnessRun,
    scope: MemoryScope | null,
    outcome: 'forgotten' | 'gone',
  ): void {
    this.logger.info(
      'memory.forgotten',
      harnessLogMeta('memory.forgotten', {
        orgId: run.orgId,
        sessionId: run.sessionId,
        runId: run.runId,
        ...(scope !== null ? { scope } : {}),
        outcome,
      }),
    );
  }

  /** One of the caller's own memories, if they may read it now (ADR-MEM-04 D2: a forget card shows its words). */
  async getOwn(viewer: MemoryViewer, memoryId: string): Promise<MemoryView> {
    return memoryView(await this.ownVisible(viewer, memoryId));
  }

  /** The owner may always delete their own memory, whether or not they may still read it. */
  async deleteOwn(viewer: MemoryViewer, memoryId: string): Promise<void> {
    const entry = await this.deleteBuried(
      viewer.orgId,
      memoryId,
      (found) =>
        found.ownerId === viewer.userId && OWN_SCOPES.includes(found.scope),
    );
    if (entry === null) throw memoryNotFound();
    this.logGovernance('memory.deleted', viewer, entry);
  }

  /**
   * Deletes `memoryId` with its fact buried (ADR-MEM-03 D4, ADR-MEM-04): the words buried are the words deleted, so
   * the delete holds only while the memory still has the content read; an edit landing in between is read and
   * buried in turn. Buried before the delete (a failed bury leaves the memory for a retry) and after it (a review
   * accepting it meanwhile lifts the tombstone; the last of the two to finish leaves it buried). Null: it is gone.
   * `statuses`: only while it has one of them, checked by the delete itself; otherwise refused, and not left buried.
   */
  private async deleteBuried(
    orgId: string,
    memoryId: string,
    owns: (entry: MemoryEntry) => boolean | Promise<boolean>,
    statuses?: readonly MemoryStatus[],
  ): Promise<MemoryEntry | null> {
    // Each attempt buries the content it read; an edit in between means a later one buries other words.
    const buried: MemoryEntry[] = [];
    for (let attempt = 0; attempt < DELETE_ATTEMPTS; attempt += 1) {
      const entry = await this.store.get(orgId, memoryId);
      if (entry === null) return null;
      if (!(await owns(entry))) throw memoryNotFound();
      if (statuses?.includes(entry.status) === false) {
        await this.withdrawBuried(buried);
        throw memoryNotReviewable();
      }
      await this.bury(entry);
      buried.push(entry);
      const { content } = entry;
      if (await this.store.delete(orgId, memoryId, { content, statuses })) {
        await this.bury(entry);
        return entry;
      }
    }
    // The last delete lost to a decision the loop no longer re-reads: as above, a memory kept is not left buried.
    const last =
      statuses === undefined ? null : await this.store.get(orgId, memoryId);
    if (last !== null && statuses?.includes(last.status) === false) {
      await this.withdrawBuried(buried);
    }
    throw memoryNotReviewable();
  }

  /**
   * Takes back the marks a delete that lost to an acceptance left, for every content it buried; other deletes of the
   * fact stay buried. Deleted meanwhile after all (a delete sharing this memory's mark), it is buried again.
   */
  private async withdrawBuried(buried: readonly MemoryEntry[]): Promise<void> {
    const [first] = buried;
    if (first === undefined) return;
    for (const entry of buried) {
      const tombstoneId = tombstoneIdOf(entry);
      if (tombstoneId === null) continue;
      await this.store.withdrawBury(entry.orgId, tombstoneId, entry.memoryId);
    }
    if ((await this.store.get(first.orgId, first.memoryId)) === null) {
      for (const entry of buried) await this.bury(entry);
    }
  }

  /** Lifts the tombstone of a memory that is kept; deleted meanwhile, it is buried again. */
  private async unbury(
    entry: MemoryEntry,
    keep?: { buriedBy: string },
  ): Promise<void> {
    const tombstoneId = tombstoneIdOf(entry);
    if (tombstoneId === null) return;
    await this.store.unbury(entry.orgId, tombstoneId, keep);
    if ((await this.store.get(entry.orgId, entry.memoryId)) === null) {
      await this.bury(entry);
    }
  }

  /**
   * ADR-MEM-03 D4: the person deleted it, so the same fact proposed again waits for them. Buried before the delete:
   * the store commits the two apart, and a delete that went first and a bury that failed left nothing for a retry to
   * find, so the fact came back unreviewed. The bury is idempotent, so a retry after either failure completes both.
   */
  private async bury(entry: MemoryEntry): Promise<void> {
    const tombstone = tombstoneFor(entry, this.now());
    if (tombstone !== null) await this.store.bury(tombstone);
  }

  async reviewOwn(
    viewer: MemoryViewer,
    memoryId: string,
    decision: ReviewDecision,
    expectedCurrentMemoryId?: string | null,
  ): Promise<MemoryView | null> {
    const entry = await this.ownVisible(viewer, memoryId);
    return this.review(viewer, entry, decision, expectedCurrentMemoryId);
  }

  protected async review(
    viewer: MemoryViewer,
    entry: MemoryEntry,
    decision: ReviewDecision,
    expectedCurrentMemoryId?: string | null,
  ): Promise<MemoryView | null> {
    if (entry.status === 'accepted') {
      throw memoryNotReviewable('This memory was already accepted');
    }
    if (decision === 'rejected') {
      await this.deleteBuried(
        viewer.orgId,
        entry.memoryId,
        (found) => found.ownerId === viewer.userId,
        // Accepted in another tab since it was read, deleting it would take the memory it replaced with it.
        UNACCEPTED_STATUSES,
      );
      this.logGovernance('memory.reviewed', viewer, entry, { decision });
      return null;
    }
    requireShownVersion(entry, expectedCurrentMemoryId);
    const now = this.now();
    // Accepted from a card that named the version current then, it replaces that version.
    const waited = entry.settleReason === 'target_changed';
    const { replaces = null } = entry;
    let target: Pick<MemoryEntry, 'memoryId' | 'status'> | null = null;
    if (waited) {
      target = await this.heldTarget(entry, now);
    } else if (replaces !== null) {
      target = { memoryId: replaces, status: 'accepted' };
    }
    const updated = await this.accept(
      entry,
      {
        label:
          entry.label?.complete === true ? entry.label : DECLASSIFIED_LABEL,
        reviewedBy: principalRefFor(viewer.userId),
        reviewedAt: now,
        updatedAt: now,
        ...(waited
          ? {
              replaces: target?.memoryId ?? null,
              settleReason: null,
              currentHead: null,
            }
          : {}),
      },
      target,
    );
    if (updated === null) {
      // Still current and waiting with the status read: held or released since, so the card decided from is stale.
      const stored = await this.store.get(viewer.orgId, entry.memoryId);
      if (stored?.status === entry.status && isCurrent(stored)) {
        throw memoryChanged();
      }
      throw memoryNotReviewable();
    }
    if (updated === 'replaced_changed') {
      // The review did not happen: no label, reviewer or audit line was written.
      await this.holdForChangedTarget(entry, now);
      throw memoryChanged();
    }
    // The person kept it again: a later restatement of it is kept as any other. Never the tombstone a delete of this
    // same memory is writing meanwhile (ADR-MEM-04: the tombstone names the memory whose delete buried it), so a
    // forget racing this acceptance keeps it whatever the order. A tombstone from before that was recorded has no
    // memory: gone now, the memory is buried again.
    await this.unbury(updated, { buriedBy: updated.memoryId });
    this.logGovernance('memory.reviewed', viewer, entry, {
      decision,
      declassified: entry.label?.complete !== true,
    });
    return memoryView(updated);
  }

  /** The owner's memory, if they may see it now (decision 4); not found otherwise. */
  private async ownVisible(
    viewer: MemoryViewer,
    memoryId: string,
  ): Promise<MemoryEntry> {
    const entry = await this.store.get(viewer.orgId, memoryId);
    if (
      entry?.ownerId !== viewer.userId ||
      !OWN_SCOPES.includes(entry.scope) ||
      !(await this.visibleOwn(viewer, [entry])).has(memoryId)
    ) {
      throw memoryNotFound();
    }
    return entry;
  }

  private async visibleOwn(
    viewer: MemoryViewer,
    entries: readonly MemoryEntry[],
  ): Promise<Set<string>> {
    const visible = await this.passing(viewer, entries);
    if (viewer.knowledgeLimited) return visible;
    for (const entry of entries) {
      if (entry.label?.complete !== true && entry.status !== 'accepted') {
        visible.add(entry.memoryId);
      }
    }
    return visible;
  }

  /**
   * Which of `entries` pass for `run`'s person now, checked with a short-lived credential of theirs. Where no
   * credential can be made here only memories drawn from no record pass; a refused person (deleted, disabled, not a
   * person, org inactive) is given none, as `searchForRun` gives none. A check that cannot run is an error, never
   * "none pass": the worker then marks its slot unavailable instead of journaling an empty one.
   */
  private async passingNow(
    orgId: string,
    run: HarnessRun,
    entries: readonly MemoryEntry[],
  ): Promise<{
    passed: Set<string>;
    check: 'checked' | 'no_authority' | 'refused';
  }> {
    if (this.actors === undefined) {
      return {
        check: 'no_authority',
        passed: new Set(
          entries
            .filter(
              (entry) =>
                entry.label?.sources.length === 0 &&
                namesAllTo(entry, run.actorId),
            )
            .map((entry) => entry.memoryId),
        ),
      };
    }
    if (entries.length === 0) return { check: 'checked', passed: new Set() };
    const actor = await this.actors.authorize(orgId, run.actorId);
    if ('refused' in actor) return { check: 'refused', passed: new Set() };
    const passed = await this.passingOrFail(
      { orgId, userId: run.actorId, authorization: actor.authorization },
      entries,
      run.sessionId,
    );
    return { check: 'checked', passed };
  }

  /** `passing` for a run's worker: a check that cannot be made is an error, never "none pass". */
  private async passingOrFail(
    viewer: MemoryViewer,
    entries: readonly MemoryEntry[],
    sessionId: string,
  ): Promise<Set<string>> {
    const checked = await this.access.checkTurns(
      ...this.labelCheck(viewer, entries, sessionId),
      'recall_unavailable',
    );
    if (!(checked instanceof Set)) {
      throw new HarnessUnavailableError('Memory access cannot be checked now');
    }
    return checked;
  }

  /**
   * The memories whose label passes for the viewer, one batch, nothing cached. One that may rest on reads its label
   * does not name passes for its owner alone.
   */
  protected async passing(
    viewer: MemoryViewer,
    entries: readonly MemoryEntry[],
    sessionId?: string,
  ): Promise<Set<string>> {
    const [checkedAs, turns] = this.labelCheck(viewer, entries, sessionId);
    if (turns.length === 0) return new Set();
    return this.access.passingTurns(checkedAs, turns);
  }

  /** The viewer and the complete labels of `entries`, newest first, as the label check takes them. */
  private labelCheck(
    viewer: MemoryViewer,
    entries: readonly MemoryEntry[],
    sessionId?: string,
  ): [CitationViewer, LabelledTurn[]] {
    const labelled = entries.filter(
      (entry) =>
        entry.label?.complete === true && namesAllTo(entry, viewer.userId),
    );
    return [
      {
        authorization: viewer.authorization,
        orgId: viewer.orgId,
        ...(sessionId !== undefined ? { sessionId } : {}),
        ...(viewer.requestId !== undefined
          ? { requestId: viewer.requestId }
          : {}),
        surface: 'memory',
      },
      labelled
        .sort(newestFirst)
        .map((entry) => ({ id: entry.memoryId, label: entry.label })),
    ];
  }

  private refused(
    run: HarnessRun,
    code:
      | 'MEMORY_INVALID'
      | 'MEMORY_WRITE_NOT_GRANTED'
      | 'MEMORY_LIMIT'
      | 'MEMORY_REPLACE_UNKNOWN',
    message: string,
  ): HarnessMemoryRefusedError {
    this.logger.warn(
      'memory.refused',
      harnessLogMeta('memory.refused', {
        orgId: run.orgId,
        sessionId: run.sessionId,
        runId: run.runId,
        reason: code,
      }),
    );
    return new HarnessMemoryRefusedError(code, message);
  }

  protected logGovernance(
    event: string,
    viewer: MemoryViewer,
    entry: MemoryEntry,
    extra: Record<string, unknown> = {},
  ): void {
    this.logger.info(
      event,
      harnessLogMeta(event, {
        orgId: viewer.orgId,
        actorId: viewer.userId,
        requestId: viewer.requestId,
        memoryId: entry.memoryId,
        scope: entry.scope,
        status: entry.status,
        ...extra,
      }),
    );
  }
}
