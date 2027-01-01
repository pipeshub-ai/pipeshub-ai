import { typedQuestion } from '../../../libs/utils/thread-text';
import { FrameVersion, servesOutcomeFrames } from './frame-version';
import { CostPush } from './cost-push';
import type { RunSpendReader } from '../application/run-spend';
import {
  childOf,
  HarnessRun,
  TERMINAL_RUN_STATUSES,
} from '../domain/execution';
import { dependencyHealth } from '../ops/dependency-health';
import { DASHBOARD_PROPOSED } from '../domain/dashboard-proposals';
import { JournalEvent } from '../domain/journal';
import { JournalService } from '../application/journal-service';
import {
  harnessLogMeta,
  HarnessLogger,
  runLogFields,
  silentHarnessLogger,
} from '../application/harness-log';
import {
  CitationViewer,
  SharedCitationService,
} from '../application/shared-citations';
import { SharedArtifactService } from '../application/shared-artifacts';
import { hiddenRunEvents, OwnRunViews } from '../application/own-answers';
import {
  ConversationReader,
  RunConversationView,
} from '../ports/conversation-reader';
import { JournalStore } from '../ports/journal-store';
import { JournalTail, JournalTailSubscription } from '../ports/journal-tail';
import { LiveBus, LiveBusSubscription } from '../ports/live-bus';
import {
  AGUI,
  AGUI_CUSTOM,
  Audience,
  formatSseFrame,
  LiveDelta,
  ProjectedFrame,
  SSE_HEARTBEAT,
} from './frames';
import {
  ArtifactAccess,
  artifactVersionKey,
  cardArtifactRef,
  MarkerArtifactRef,
  markerArtifactRefs,
  messageArtifactIds,
  messageArtifactRefs,
} from './artifact-access';
import { CitationAccess } from './citation-access';
import {
  CheckedSource,
  checkedSources,
  citationDataOf,
  messageSources,
  sourceKey,
} from './citation-source';
import { ChildInteractions, StateFrame } from './child-interactions';
import {
  LAST_WAIT_MS,
  LiveSources,
  type OwnBroughtCheck,
  type OwnSourceCheck,
  TAKE_BACK,
  watchRequestAgain,
} from './live-sources';
import { OwnerRecords, ownerSources, RunReads } from './owner-records';
import { planReplay, ReplayOptions } from './replay';
import {
  ENGINE_PROGRESS,
  RunProjector,
  TELEMETRY_RECORDED,
} from './run-projector';
import {
  broughtInRun,
  readAsAgentBy,
  readByActor,
  RunJournals,
} from './run-sources';
import { mayReceiveMeasurementFrames } from '../../user_management/services/user-admin.service';
import { type AnswerAccess, AUDIENCE_VIEWS } from './audiences';
import {
  rowAuthorOf,
  writerOf,
} from '../../../libs/repositories/conversation/chat-files';
import { conversationLink } from '../domain/run-end-notice';
import {
  RunJournalFollowing,
  RunJournalReader,
} from '../application/run-journal-reader';
import {
  parseStreamId,
  positionalId,
  StreamCursor,
  StreamPosition,
  withChildState,
} from './stream-id';
import {
  detachedInterval,
  spawnDetached,
} from '../../../libs/context/orgContext';

/**
 * One SSE subscription to a durable run (REPORT 6.2.4, 7.1): replay what the
 * journal and the LiveBus already hold from the client's `Last-Event-ID`,
 * then follow both until the run ends. Closing the stream only unsubscribes;
 * the run goes on (REPORT 8 intentional change).
 *
 * The journal is the truth: every frame can be rebuilt from it. The LiveBus
 * only makes a message appear token by token, so when it is down, when the
 * client cannot keep up, or when its buffer expired, the stream falls back
 * to message granularity from the journal without losing or repeating
 * anything the client has (L-2, L-4, L-5).
 */

const HEARTBEAT_MS = 15_000;
/** Unsent bytes at which a client counts as not keeping up. One catch-up burst alone fills Node's socket buffer. */
const MAX_UNSENT_BYTES = 1024 * 1024;
const ARTIFACT_PRESENTED = 'x.pipeshub.artifact.presented';

const TERMINAL_EVENTS = new Set([
  'run.completed',
  'run.cancelled',
  'run.failed',
  'run.quarantined',
]);

/** Whether the run waits at an approval after `events`, suspended; `before`: whether it did before them. */
const parkedAfter = (
  events: readonly JournalEvent[],
  runId: string,
  before = false,
): boolean =>
  events.reduce((parked, { type, runId: of, data }) => {
    if (of !== runId) return parked;
    if (type === 'run.suspended') return data?.['reason'] === 'approval';
    return (
      parked &&
      type !== 'run.resumed' &&
      type !== 'run.claimed' &&
      !TERMINAL_EVENTS.has(type)
    );
  }, before);

export interface FrameSink {
  /** False when Node's socket buffer is full; `pending` says by how much. */
  write(chunk: string): boolean;
  end(): void;
  onDrain(listener: () => void): void;
  /** Bytes the socket has not sent yet. */
  readonly pending: number;
}

export interface StreamRequest {
  run: HarnessRun;
  audience: Audience;
  /** Who is watching; absent: the run's actor, or on a shared view nobody, who reads no answer. */
  viewerId?: string;
  title?: string;
  lastEventId?: string;
  requestId?: string;
  /** The viewer's own bearer credential: a shared view checks their access with it. */
  authorization?: string;
  /** The frames' revision the client asked for (`X-PipesHub-Frames`, WP-100); absent: the legacy frames. */
  frames?: FrameVersion;
}

export interface StreamHandle {
  close(reason?: string): void;
  /** Settles when the stream has ended (run finished or closed). */
  readonly done: Promise<void>;
}

type JournalReader = Pick<JournalStore<unknown>, 'readRun'>;

export interface RunStreamServiceOptions {
  journal: JournalReader;
  journals: JournalService;
  tail: JournalTail;
  conversations: ConversationReader;
  /** What of a finished conversation its watcher may read; absent: a shared view reads none of it. */
  conversationView?: RunConversationView;
  liveBus: LiveBus | null;
  logger?: HarnessLogger;
  heartbeatMs?: number;
  sharedCitations?: SharedCitationService;
  sharedArtifacts?: SharedArtifactService;
  /** The Node's reader of run journals, shared with its commits; its own when absent. */
  runJournal?: RunJournalReader;
  /** The ledger's reading of a run's spend, pushed to an owner reading the outcome frames (WP-100); absent: none. */
  spend?: RunSpendReader;
  /** The least time between two pushed spend reads (`COST_PUSH_MIN_MS`). */
  costPushMs?: number;
  /**
   * Whether a finished run still shows its actor its answer, and the request a job belongs to; absent: a replay shows
   * it whatever the chat hides.
   */
  ownRuns?: OwnRuns;
  /** What the actor of a run still going can open of its sources now; absent: its frames name them unchecked. */
  ownSources?: OwnSourceCheck;
  /** What the actor brought to the chat themselves; absent: nothing a service agent read is confirmed. */
  ownBrought?: OwnBroughtCheck;
}

export class RunStreamService {
  private readonly journal: JournalReader;
  private readonly journals: JournalService;
  private readonly tail: JournalTail;
  private readonly conversations: ConversationReader;
  private readonly conversationView: RunConversationView | null;
  private readonly liveBus: LiveBus | null;
  private readonly logger: HarnessLogger;
  private readonly heartbeatMs: number;
  private readonly sharedCitations: SharedCitationService;
  private readonly sharedArtifacts: SharedArtifactService;
  private readonly runJournal: RunJournalReader;
  private readonly spend: RunSpendReader | null;
  private readonly costPushMs: number | undefined;
  private readonly ownRuns: OwnRuns | null;
  private readonly ownSources: OwnSourceCheck | null;
  private readonly ownBrought: OwnBroughtCheck;

  constructor(options: RunStreamServiceOptions) {
    this.ownRuns = options.ownRuns ?? null;
    this.ownSources = options.ownSources ?? null;
    this.ownBrought =
      options.ownBrought ??
      (() =>
        Promise.reject(new Error('Nothing can say what the asker brought')));
    this.journal = options.journal;
    this.journals = options.journals;
    this.tail = options.tail;
    this.conversations = options.conversations;
    this.conversationView = options.conversationView ?? null;
    this.liveBus = options.liveBus;
    this.logger = options.logger ?? silentHarnessLogger;
    this.heartbeatMs = options.heartbeatMs ?? HEARTBEAT_MS;
    this.spend = options.spend ?? null;
    this.costPushMs = options.costPushMs;
    this.sharedCitations =
      options.sharedCitations ?? new SharedCitationService(null, this.logger);
    this.sharedArtifacts =
      options.sharedArtifacts ?? new SharedArtifactService(null, this.logger);
    this.runJournal =
      options.runJournal ??
      new RunJournalReader({
        journal: this.journal,
        journals: this.journals,
        logger: this.logger,
      });
  }

  open(request: StreamRequest, sink: FrameSink): StreamHandle {
    return new RunStream(this, request, sink).start();
  }

  /** @internal */
  deps(): {
    journal: JournalReader;
    journals: JournalService;
    tail: JournalTail;
    conversations: ConversationReader;
    conversationView: RunConversationView | null;
    liveBus: LiveBus | null;
    logger: HarnessLogger;
    heartbeatMs: number;
    sharedCitations: SharedCitationService;
    sharedArtifacts: SharedArtifactService;
    runJournal: RunJournalReader;
    spend: RunSpendReader | null;
    costPushMs: number | undefined;
    ownRuns: OwnRuns | null;
    ownSources: OwnSourceCheck | null;
    ownBrought: OwnBroughtCheck;
  } {
    return {
      journal: this.journal,
      journals: this.journals,
      tail: this.tail,
      conversations: this.conversations,
      conversationView: this.conversationView,
      liveBus: this.liveBus,
      logger: this.logger,
      heartbeatMs: this.heartbeatMs,
      sharedCitations: this.sharedCitations,
      sharedArtifacts: this.sharedArtifacts,
      runJournal: this.runJournal,
      spend: this.spend,
      costPushMs: this.costPushMs,
      ownRuns: this.ownRuns,
      ownSources: this.ownSources,
      ownBrought: this.ownBrought,
    };
  }
}

/** The sources live deltas name; the worker sends the list when it changes. */
const citedIn = (deltas: readonly LiveDelta[]): unknown[] =>
  deltas.flatMap(({ data }) =>
    Array.isArray(data['citations']) ? data['citations'] : [],
  );

/**
 * The events a model's words come in, its titles, goals, questions and file names among them; what it asks of a tool
 * comes with its response.
 */
const SAYS: ReadonlySet<string> = new Set([
  'model.response',
  ENGINE_PROGRESS,
  'x.pipeshub.answer.finalized',
  'x.pipeshub.goal.presented',
  'x.pipeshub.artifact.presented',
  DASHBOARD_PROPOSED,
  'x.pipeshub.command.expanded',
  'task.created',
  'task.updated',
  'child.spawned',
  'interaction.requested',
]);

/**
 * Those of `SAYS` that come between a result and the answer. They can hold a model's words too (a goal, a plan's titles,
 * output), so the first one waits for a check as words do; the answer's own words after it still get theirs.
 */
const isProgress = ({ type, data }: JournalEvent): boolean =>
  type === 'task.updated' ||
  type === 'child.spawned' ||
  type === DASHBOARD_PROPOSED ||
  // An engine's last line holds what it answered.
  (type === ENGINE_PROGRESS && data?.['kind'] !== 'finished');

type Says = 'words' | 'progress' | undefined;

/** Where words stand in one read of the journal beside what reached the model: those after it can hold it. */
class Batch {
  saysBefore: Says;
  brings = false;
  saysAfter: Says;

  brought(): void {
    this.brings = true;
    this.saysAfter = undefined;
  }

  /** `isNew`: the event names something the run had not read yet. A person's decision may come hours after the last. */
  add(event: JournalEvent, isNew: boolean): void {
    if (
      isNew ||
      event.type === 'tool.outcome' ||
      event.type === 'interaction.resolved'
    )
      this.brought();
    else if (!SAYS.has(event.type)) return;
    else {
      const at = this.brings ? 'saysAfter' : 'saysBefore';
      if (!isProgress(event)) this[at] = 'words';
      else this[at] ??= 'progress';
    }
  }
}

type OwnRuns = Pick<OwnRunViews, 'hidden'> &
  Partial<Pick<OwnRunViews, 'requestOf'>>;

/** Why nothing of the answer shows while a check of its sources can't be made: the mark a saved answer has then. */
const UNCONFIRMED = { redacted: true, reason: 'access_check_unavailable' };

class RunStream implements StreamHandle {
  private readonly deps: ReturnType<RunStreamService['deps']>;
  private projector!: RunProjector;
  private chain: Promise<void> = Promise.resolve();
  private tailSub: JournalTailSubscription | null = null;
  /** What this Node's own reads of the run bring, handed over as they answer. */
  private journalSub: RunJournalFollowing | null = null;
  /** The owner's view of its live children's interactions (UX3); null for other audiences. */
  private children: ChildInteractions | null = null;
  private readonly childSubs = new Map<string, JournalTailSubscription>();
  private busSub: LiveBusSubscription | null = null;
  /** The run's spend pushed as the ledger moves (WP-100); null unless the owner reads the outcome frames. */
  private cost: CostPush | null = null;
  private heartbeat: NodeJS.Timeout | null = null;
  /** Set while an ask a held grant covers waits for Node's answer (WP115-FU-2). */
  private heldTimer: NodeJS.Timeout | null = null;
  private closed = false;
  private congested = false;
  /** A rebuild after the client fell behind (L-4) is queued. */
  private resyncing = false;
  private frames = 0;
  /** The id of the last frame this client has: an `a:` end is placed after it. */
  private lastSentId: string | null = null;
  /** Frames stating a child's card since the last positional frame: their place in its id. */
  private stated = 0;
  private readonly droppedFences = new Set<number>();
  /** A shared view's citation access, decided once per subscription (C-6). */
  private citations: CitationAccess | null = null;
  /** Sources the run's journal cited, by `sourceKey`, until the access is decided. */
  private readonly citedSources = new Map<string, CheckedSource>();
  /** A shared view's artifact access (SS0), widened as new artifacts appear. */
  private artifacts = ArtifactAccess.hideAll();
  /** Artifact versions already decided for this subscription, so each is asked about once. */
  private readonly decidedArtifacts = new Set<string>();
  /**
   * The owner's access to what the run's tools read, re-checked when the stream reads the journal (C-6 for the owner),
   * and for a run still going as its answer is written (`live`); null for any other view.
   */
  private owner: OwnerRecords | null = null;
  /** The run is suspended at an approval, by its journal: no frame says so while nothing of the answer is sent. */
  private parked = false;
  /** What the asker of a run still going can open of the sources its answer names; null for any other view. */
  private readonly live: LiveSources | null;
  /** Whether this stream's reader may see the run's measurement frames; null until a journal read carries one. */
  private measurementFrames: boolean | null = null;
  /** The first read waits for a check that says its sources are open; until then only the reason is sent. */
  private held = false;
  /** The first read is out: from then on what comes while no check can be made waits (`passes`). */
  private opened = false;
  /** The journals of the run's children, and theirs, for what they read. */
  private readonly childJournals = new RunJournals(
    (childRunId, after) => this.readRunJournal(childRunId, after),
    (error) => {
      this.journalUnread(error);
    },
  );
  /** A job's: the journals of the request it belongs to and of all its runs, while that goes on. */
  private readonly requestJournals = new RunJournals(
    (runId, after) => this.readRunJournal(runId, after),
    (error) => {
      this.journalUnread(error);
    },
  );
  /** A job's request has ended: the chat's verdict on its answer holds for the job already. */
  private requestOver = false;
  private requestJudged = false;
  /** That verdict could not be had yet: nothing more of the job is sent until it can. */
  private lacksVerdict = false;
  /** Counts the waits that are over (`passes`): a look at the request begun in one of them says nothing any more. */
  private waited = 0;
  /** A job's: its request is looked at again this often, whatever the job does meanwhile. */
  private requestClock: NodeJS.Timeout | null = null;
  /** The sources the client's copy of the answer names. */
  private lastCited: unknown[] = [];
  /** What the run's calls read, and the sources the owner's access was decided on. */
  private readonly ownerReads = new RunReads();
  private readonly ownerSources = new Map<string, CheckedSource>();
  /** The run has ended and its actor's chat hides its answer: only its ending is sent. */
  private answerHidden: boolean | null = null;
  /** The projector's own account of the run was made again without what is hidden. */
  private foldedHidden = false;
  /** The answer was judged after the run ended, which is the last time. */
  private endJudged = false;
  /** A shared view's access to the answer, decided with the finished conversation. */
  private answer: AnswerAccess = 'undecided';
  /** The finished conversation, as the watcher may read it. */
  private finished: { conversation: Record<string, unknown> | null } | null =
    null;
  private resolveDone!: () => void;
  readonly done: Promise<void>;

  constructor(
    service: RunStreamService,
    private readonly request: StreamRequest,
    private readonly sink: FrameSink,
  ) {
    this.deps = service.deps();
    const { orgId, actorId: userId, sessionId } = request.run;
    const { ownSources: check, ownBrought } = this.deps;
    this.live =
      check !== null &&
      request.audience !== 'shared' &&
      !TERMINAL_RUN_STATUSES.has(request.run.status)
        ? new LiveSources(
            (recordIds, again) =>
              check({ orgId, userId, recordIds, ...(again && { again }) }),
            () => ownBrought({ orgId, userId, sessionId }),
          )
        : null;
    const live = this.live;
    if (live !== null)
      this.owner = new OwnerRecords(live, this.ownerReads, (item) =>
        live.hides(item),
      );
    live?.onLost(() => {
      this.enqueue(async () => {
        // A client that came back while it was held still shows what it had.
        await this.release();
        if (!this.held) this.sayLost();
      });
    });
    live?.onOpen(() => {
      this.enqueue(() => this.release());
    });
    this.done = new Promise((resolve) => {
      this.resolveDone = resolve;
    });
  }

  private journalUnread(error: unknown): void {
    this.deps.logger.warn(
      'projection.child_unread',
      harnessLogMeta('projection.child_unread', {
        ...this.fields(),
        errorType: error instanceof Error ? error.name : typeof error,
      }),
    );
  }

  private fields(): Record<string, string | number | null> {
    return {
      ...runLogFields(this.request.run),
      requestId: this.request.requestId ?? null,
      audience: this.request.audience,
    };
  }

  start(): StreamHandle {
    this.enqueue(() => this.catchUp());
    this.heartbeat = detachedInterval(() => {
      if (!this.closed) this.sink.write(SSE_HEARTBEAT);
    }, this.deps.heartbeatMs);
    const { live } = this;
    if (live !== null && childOf(this.request.run) !== null)
      this.requestClock = watchRequestAgain(
        (step) => {
          this.enqueue(step);
        },
        () => this.lookAtRequest(live),
      );
    this.sink.onDrain(() => {
      this.congested = false;
    });
    return this;
  }

  close(reason = 'client_closed'): void {
    if (this.closed) return;
    this.closed = true;
    this.live?.close();
    this.tailSub?.close();
    this.journalSub?.close();
    this.busSub?.close();
    this.cost?.close();
    for (const sub of this.childSubs.values()) sub.close();
    this.childSubs.clear();
    if (this.heartbeat !== null) clearInterval(this.heartbeat);
    if (this.requestClock !== null) clearInterval(this.requestClock);
    if (this.heldTimer !== null) clearTimeout(this.heldTimer);
    this.deps.logger.info(
      'projection.unsubscribe',
      harnessLogMeta('projection.unsubscribe', {
        ...this.fields(),
        reason,
        frames: this.frames,
        terminal: this.terminalKind(),
      }),
    );
    this.resolveDone();
  }

  private terminalKind(): string | null {
    // The projector exists once the first read ran; a stream closed before that has none.
    const projector = this.projector as RunProjector | undefined;
    return projector?.terminal?.kind ?? null;
  }

  /** `brings`: what the step holds in memory until its turn comes. */
  private enqueue(
    step: () => Promise<void>,
    brings: readonly unknown[] = [],
  ): void {
    if (brings.length > 0 && this.live?.isPaused === true)
      this.live.holdsBack(JSON.stringify(brings).length);
    this.chain = this.chain.then(async () => {
      if (this.closed) return;
      try {
        await this.passes();
        // eslint-disable-next-line @typescript-eslint/no-unnecessary-condition -- it may close while a check is waited for
        if (this.closed) return;
        await step();
      } catch (error) {
        this.deps.logger.error(
          'projection.failed',
          harnessLogMeta('projection.failed', {
            ...this.fields(),
            errorType: error instanceof Error ? error.name : typeof error,
          }),
        );
        this.sink.end();
        this.close('projection_failed');
      }
    });
  }

  /**
   * While no check can say what is open, nothing more of the running answer is sent: what comes waits here, in order,
   * for one that can, for a source lost, for more than may wait, or for the run's end, which is looked for meanwhile,
   * as is the card a stream ends at that can't show it, and a job's request, whose own look stands behind this wait.
   */
  private async passes(): Promise<void> {
    const { live } = this;
    const open = live?.passes();
    if (live === null || open === undefined) return;
    const { orgId, runId } = this.request.run;
    const projector = this.projector as RunProjector | undefined;
    let end = (): void => undefined;
    const ended = new Promise<true>((resolve) => {
      end = () => {
        resolve(true);
      };
    });
    const look = (committed?: number): void => {
      this.readRunJournal(runId, projector?.journalSeq ?? 0, committed)
        .then((events) => {
          if (
            events.some(
              (event) =>
                event.runId === runId && TERMINAL_EVENTS.has(event.type),
            )
          ) {
            live.end();
            end();
          } else if (this.handsOff && parkedAfter(events, runId, this.parked))
            live.leaveOut();
        })
        .catch((error: unknown) => {
          this.journalUnread(error);
        });
    };
    const watch = this.deps.tail.watch(orgId, runId, look);
    look();
    let looked: Promise<void> = Promise.resolve();
    const requestClock =
      childOf(this.request.run) === null || this.requestJudged
        ? null
        : watchRequestAgain(
            (step) => {
              looked = step();
            },
            async () => {
              const isJudged = await this.lookAtRequest(live);
              if (this.answerHidden === true) live.leaveOut();
              return isJudged;
            },
          );
    let isEnd: boolean;
    try {
      await open;
      if (requestClock !== null) clearInterval(requestClock);
      // Its verdict comes before what waited, but the run's end doesn't wait for it: that asks for itself.
      isEnd = (await Promise.race([ended, looked])) === true;
    } finally {
      watch.close();
      if (requestClock !== null) clearInterval(requestClock);
      this.waited += 1;
    }
    // What waited comes before the end is read: it goes by the end's own verdict too.
    if (isEnd && requestClock !== null) await this.ownAnswerHidden(true);
  }

  /**
   * Through the Node's reader: what a stream or a commit here already read is not read again (QA22-F3).
   * `committed`: the seq a tail signal named, which a store read under way may already cover.
   */
  private readRunJournal(
    runId: string,
    after: number,
    committed?: number,
  ): Promise<JournalEvent[]> {
    return this.deps.runJournal.read(
      this.request.run.orgId,
      runId,
      after,
      committed,
    );
  }

  private async readJournal(
    after: number,
    committed?: number,
  ): Promise<JournalEvent[]> {
    return this.decided(
      await this.readRunJournal(this.request.run.runId, after, committed),
      after === 0,
    );
  }

  /**
   * Nothing of the answer is sent: its actor's chat hides it, or it is still written and a source of it was lost, or
   * can't be checked yet, or could not be by the run's end and the chat has not judged the answer either.
   */
  private get silent(): boolean {
    const { live } = this;
    if (this.held || this.answerHidden === true || live?.lost === true)
      return true;
    const isJudged = this.endJudged && this.deps.ownRuns !== null;
    return live?.silenced === true && !isJudged;
  }

  /**
   * The last thing said of an answer whose source was lost: the places of those sources, empty, and that all shown of it
   * goes. Its text stops there, and the run's end brings the saved answer as the chat shows it.
   */
  private sayLost(): void {
    if (this.owner === null) return;
    const { audience } = this.request;
    if (audience !== 'owner') {
      // The bot drops all it posted of the answer, its steps included; who reads the end alone has none.
      if (audience !== 'shared' && AUDIENCE_VIEWS[audience].retractions)
        this.sendState([
          {
            frame: {
              type: AGUI.CUSTOM,
              name: AGUI_CUSTOM.MESSAGE_DISCARDED,
              value: { reason: TAKE_BACK.value.reason },
            },
            held: [],
          },
        ]);
      return;
    }
    this.sendState([
      {
        frame: {
          type: AGUI.STATE_DELTA,
          runId: this.request.run.runId,
          delta: [
            ...(this.lastCited.length > 0
              ? [
                  {
                    op: 'replace',
                    path: '/citations',
                    value: this.owner.citations(this.lastCited),
                  },
                ]
              : []),
            TAKE_BACK,
          ],
        },
        held: this.children?.held() ?? [],
      },
    ]);
  }

  /** A shared view's access to what `events` cite and present is decided before any of them is projected. */
  private async decided(
    read: JournalEvent[],
    reread: boolean,
  ): Promise<JournalEvent[]> {
    // What a running answer rests on is asked about first: a read that repeats its journal shows nothing of a lost one.
    if (this.live !== null) await this.decideLive(read, this.live, reread);
    const ended = read.some(
      (event) =>
        event.runId === this.request.run.runId &&
        TERMINAL_EVENTS.has(event.type),
    );
    if (this.live !== null && !ended && !this.held)
      await this.judgeRequest(this.live);
    // A read that is held shows nothing: the one made after it asks.
    if (ended || !this.held) await this.ownAnswerHidden(ended);
    if (this.silent && !this.held && !this.foldedHidden) {
      this.foldedHidden = true;
      await this.refoldHidden();
    }
    const events = this.silent ? hiddenRunEvents(read) : read;
    await this.decideOwnerRecords(events);
    await this.decideCitations(events);
    await this.decideArtifacts(events);
    await this.decideMeasurementFrames(events);
    return events;
  }

  /**
   * The chat's verdict on the answer of a job's request that has ended, for a read that sends something of the job:
   * without one an open stream waits, and a read from the start is held.
   */
  private async judgeRequest(live: LiveSources): Promise<void> {
    if (!this.requestOver || this.requestJudged) return;
    if (this.opened) {
      await this.lookAtRequest(live);
      await this.passes();
      return;
    }
    try {
      await this.ownAnswerHidden(false, true);
    } catch (error) {
      this.journalUnread(error);
      this.lacksVerdict = true;
      live.doubt();
      this.held = live.held;
    }
  }

  /** What was projected before the answer was hidden is in no frame after it: the last one repeats the whole answer. */
  private async refoldHidden(): Promise<void> {
    const projector = this.projector as RunProjector | undefined;
    const through = projector?.journalSeq ?? 0;
    if (projector === undefined || through === 0) return;
    const sent = await this.readRunJournal(this.request.run.runId, 0);
    projector.refold(
      hiddenRunEvents(sent.filter((event) => event.seq <= through)),
    );
  }

  /**
   * Decided before anything of the run is projected. A run still going hides nothing by this, unless it is a job whose
   * request has ended, so a stream opened on one decides again when a read brings the run's end (`ended`), before
   * anything of that read is sent. A job that ended while its request goes on is judged by what the request rests on.
   * `sure`: a check that could not be made settles nothing, and throws (`OwnRunViews.hidden`).
   */
  private async ownAnswerHidden(ended = false, sure = false): Promise<boolean> {
    const { run, audience } = this.request;
    const over = ended || TERMINAL_RUN_STATUSES.has(run.status);
    if (
      this.answerHidden === null ||
      (over && !this.endJudged) ||
      (this.requestOver && !this.requestJudged)
    ) {
      const { requestOver, waited } = this;
      const hidden =
        audience !== 'shared' &&
        this.deps.ownRuns !== null &&
        (over || requestOver) &&
        (await this.deps.ownRuns.hidden(
          TERMINAL_RUN_STATUSES.has(run.status)
            ? run
            : { ...run, status: 'completed' },
          sure,
        ));
      if (waited !== this.waited) return this.answerHidden === true;
      this.answerHidden = hidden;
      // Only an answer settles it: a read that failed is made again.
      this.requestJudged = requestOver;
      this.endJudged = over;
    }
    return this.answerHidden;
  }

  /**
   * The run's measurement frames go to a reader who may see them now, by their stored record, whoever admitted the
   * run: asked once, when a read first brings one. Another audience never reads them (`audiences.ts`).
   */
  private async decideMeasurementFrames(
    events: readonly JournalEvent[],
  ): Promise<void> {
    const run = this.request.run;
    if (this.measurementFrames !== null || this.request.audience !== 'owner')
      return;
    if (
      !events.some(
        (e) => e.runId === run.runId && e.type === TELEMETRY_RECORDED,
      )
    )
      return;
    this.measurementFrames = await mayReceiveMeasurementFrames({
      userId: this.request.viewerId ?? run.actorId,
      orgId: run.orgId,
    });
  }

  /**
   * The owner of a run that had ended when the stream opened reads it as a conversation read shows it: what its tools
   * read is checked again with their own credential, before any frame is projected, and again whenever a read brings
   * a source not checked yet. A check that cannot be made hides every record (fail closed).
   */
  private async decideOwnerRecords(
    events: readonly JournalEvent[],
  ): Promise<void> {
    const run = this.request.run;
    if (!this.ownerChecked()) return;
    const read = this.ownerReads.add(events, run.runId);
    for (const event of events) {
      if (event.runId !== run.runId) continue;
      const cited = event.data?.['citations'];
      if (Array.isArray(cited)) read.push(...(cited as unknown[]));
    }
    let fresh = false;
    for (const source of ownerSources(read)) {
      if (this.ownerSources.has(sourceKey(source))) continue;
      this.ownerSources.set(sourceKey(source), source);
      fresh = true;
    }
    if (this.owner !== null && !fresh) return;
    const access = await this.deps.sharedCitations.decide(
      this.ownerViewer(),
      this.ownerSources.values(),
    );
    this.owner = new OwnerRecords(access, this.ownerReads);
  }

  /**
   * The asker of a run still going: what its answer names is asked about before a frame names it, again when a reply
   * ends, and afresh before the frames that end the run. A journal read from its start (`reread`) repeats what the tools read, so
   * that counts too. All it read or was given is watched beside that, cited or not, and the first words after a result
   * wait for a check from after it. The stream's first read is `held` until all journals are read and a check says all of it is open. A job's
   * rests on all that its request does.
   */
  private async decideLive(
    events: readonly JournalEvent[],
    live: LiveSources,
    reread: boolean,
  ): Promise<void> {
    const { runId, sourcesGiven } = this.request.run;
    const named: unknown[] = [];
    const batch = new Batch();
    if (reread && live.watchGiven(sourcesGiven)) batch.brought();
    if (await this.watchRequest(live, reread)) batch.brought();
    let citing: unknown[] | undefined;
    let ended = false;
    let replied = false;
    for (const event of events) {
      if (event.runId !== runId) continue;
      const read = this.ownerReads.add([event], runId);
      batch.add(event, this.watchReads(live, event, runId));
      if (event.data?.['asAgent'] === true) live.readAsAgent(read);
      if (reread) named.push(...read);
      const cited = event.data?.['citations'];
      if (Array.isArray(cited)) {
        named.push(...(cited as unknown[]));
        citing = cited as unknown[];
      }
      if (Array.isArray(cited) || TERMINAL_EVENTS.has(event.type)) ended = true;
      if (event.type === 'model.response') replied = true;
    }
    this.parked = parkedAfter(events, runId, this.parked);
    this.childJournals.spawnedBy(events, runId);
    if (batch.brings || reread) await this.watchChildren(live, batch);
    const isFirst = reread && !ended && !this.opened;
    if (!isFirst) this.waitForUnread(live);
    // The check of a read from the start, and the one of the end, are of everything already.
    const asks = !reread && !ended;
    if (batch.saysBefore !== undefined && asks)
      await live.ready(batch.saysBefore === 'words');
    if (batch.brings) live.brought(asks);
    if (asks) await live.answered();
    if (reread) this.held = false;
    if (isFirst) {
      if (this.isUnread) live.doubt();
      else await live.confirm(named);
      this.held = live.held;
      if (this.held) return;
    } else {
      const checked = live.refresh(named, {
        afresh: reread || ended,
        due: replied,
        ...((reread || ended) && { waitMs: LAST_WAIT_MS }),
      });
      await checked;
    }
    if (batch.saysAfter !== undefined)
      await live.ready(batch.saysAfter === 'words');
    if (events.some((e) => e.runId === runId && TERMINAL_EVENTS.has(e.type)))
      live.end();
    else await this.passes();
    if (citing !== undefined && !live.lost) this.lastCited = citing;
  }

  /** A journal of what the answer rests on could not be read the last time, or the chat's verdict not be had. */
  private get isUnread(): boolean {
    return (
      this.childJournals.isUnread ||
      this.requestJournals.isUnread ||
      (this.lacksVerdict && !this.requestJudged)
    );
  }

  /** While that is so nothing more is sent, as while no check answers; the clock reads it again. */
  private waitForUnread(live: LiveSources): void {
    if (!this.isUnread) return;
    live.unread(async () => {
      const batch = new Batch();
      if (await this.watchRequest(live, false)) batch.brought();
      await this.watchChildren(live, batch);
      if (batch.brings) live.brought(false);
      if (this.isUnread) throw new Error('Not all of it can be read');
    });
  }

  /**
   * What a job's request and its other runs read or were given: the job is shown no longer than their answer is.
   * `looks`: the request itself is read too. Whether something of it is new.
   */
  private async watchRequest(
    live: LiveSources,
    looks: boolean,
  ): Promise<boolean> {
    const { run } = this.request;
    const { ownRuns } = this.deps;
    if (childOf(run) === null || ownRuns?.requestOf === undefined) return false;
    let isNew = false;
    if (looks) {
      const { waited } = this;
      const request = await ownRuns.requestOf(run);
      if (waited !== this.waited) return false;
      this.requestOver =
        request === null || TERMINAL_RUN_STATUSES.has(request.status);
      if (request !== null && !this.requestOver) {
        if (live.watchGiven(request.sourcesGiven)) isNew = true;
        this.requestJournals.follow(request.runId);
      }
    }
    await this.requestJournals.next((event, runId) => {
      if (this.watchReads(live, event, runId)) isNew = true;
    });
    return isNew;
  }

  /**
   * The clock's look at a job's request while the job says nothing new itself: what it read since is asked about, and
   * once it has ended the chat's verdict on its answer holds for the job. One that fails is made again, and until the
   * verdict is known the job waits, as while no check answers. Whether it is, so that nothing more is to look at.
   */
  private async lookAtRequest(live: LiveSources): Promise<boolean> {
    const { waited } = this;
    const isLeft = (): boolean => waited !== this.waited;
    try {
      const was = this.silent;
      const isNew = await this.watchRequest(live, true);
      if (isLeft()) return true;
      if (isNew) live.brought();
      const isHidden = await this.ownAnswerHidden(false, true);
      if (isHidden && !was && !isLeft()) this.sayLost();
    } catch (error) {
      this.journalUnread(error);
    }
    if (isLeft()) return true;
    this.lacksVerdict = this.requestOver && !this.requestJudged;
    this.waitForUnread(live);
    return this.requestJudged;
  }

  /** What an event says `runId` read, as its actor or as a service agent, or was sent. Whether it read something new. */
  private watchReads(
    live: LiveSources,
    event: JournalEvent,
    runId: string,
  ): boolean {
    live.bringsNow(broughtInRun(event));
    const isNew = live.watch(readByActor(event, runId));
    return live.watchAsAgent(readAsAgentBy(event, runId)) || isNew;
  }

  /** What the run's children read reaches its answer too: theirs is added to `batch`. */
  private watchChildren(live: LiveSources, batch: Batch): Promise<void> {
    return this.childJournals.next((event, child) => {
      batch.add(event, this.watchReads(live, event, child));
    });
  }

  /** The owner reads a run that had ended when the stream opened: what its tools read is checked again. */
  private ownerChecked(): boolean {
    return (
      this.request.audience === 'owner' &&
      TERMINAL_RUN_STATUSES.has(this.request.run.status)
    );
  }

  private ownerViewer(): CitationViewer {
    const run = this.request.run;
    return {
      authorization: this.request.authorization,
      orgId: run.orgId,
      sessionId: run.sessionId,
      runId: run.runId,
      ...(this.request.requestId !== undefined
        ? { requestId: this.request.requestId }
        : {}),
      surface: 'stream',
    };
  }

  /**
   * A shared view checks its access once, before the run's end is projected:
   * every citation frame (the final `/citations`, the final snapshot,
   * `RUN_FINISHED`) comes at or after it. The check covers what the journal
   * cited and the finished conversation `RUN_FINISHED` carries.
   */
  private async decideCitations(
    events: readonly JournalEvent[],
  ): Promise<void> {
    if (this.request.audience !== 'shared' || this.citations !== null) return;
    const run = this.request.run;
    let ended = false;
    for (const event of events) {
      if (event.runId !== run.runId) continue;
      for (const source of checkedSources(event.data?.['citations'])) {
        this.citedSources.set(sourceKey(source), source);
      }
      if (TERMINAL_EVENTS.has(event.type)) ended = true;
    }
    if (!ended) return;
    const conversation =
      await this.deps.conversations.finishedConversation(run);
    this.citations = await this.deps.sharedCitations.decide(
      {
        authorization: this.request.authorization,
        orgId: run.orgId,
        sessionId: run.sessionId,
        runId: run.runId,
        ...(this.request.requestId !== undefined
          ? { requestId: this.request.requestId }
          : {}),
        surface: 'stream',
      },
      [
        ...this.citedSources.values(),
        ...messageSources(conversation?.['messages']),
      ],
    );
    const view = await this.visible(conversation);
    this.finished = { conversation: view };
    // The run's answer as the watcher reads it, by its place among the stored rows: a row they may not read whole
    // keeps neither its run nor its text.
    const at = (
      (conversation?.['messages'] ?? []) as Array<Record<string, unknown>>
    ).findIndex(
      (row) =>
        row['runId'] === run.runId &&
        (row['messageType'] === 'bot_response' ||
          row['messageType'] === 'error'),
    );
    const rows = (view?.['messages'] ?? []) as Array<Record<string, unknown>>;
    const answer = at === -1 ? undefined : rows[at];
    // Another person's failed run reads to the watcher as failed, its reason left with its asker.
    this.answer =
      answer === undefined || answer['answerHidden'] !== undefined
        ? 'withheld'
        : answer['reasonWithheld'] === true
          ? 'failed'
          : 'shown';
  }

  /**
   * `conversation` as whoever watches this stream may read it: another person's turns are re-checked for them, and
   * the owner of an ended run gets no citation they can no longer read, whatever the view left (fail closed).
   */
  private async visible(
    conversation: Record<string, unknown> | null,
  ): Promise<Record<string, unknown> | null> {
    const seen = await this.visibleTo(conversation);
    if (seen === null || !this.ownerChecked()) return seen;
    const messages = seen['messages'];
    // Its citations and its calls' results, judged on one check over what the conversation cites and the run read.
    const access = await this.deps.sharedCitations.decide(this.ownerViewer(), [
      ...this.ownerSources.values(),
      ...ownerSources(
        Array.isArray(messages) ? messages.flatMap(citationDataOf) : [],
      ),
    ]);
    return {
      ...seen,
      messages: new OwnerRecords(access, this.ownerReads).messages(messages),
    };
  }

  private async visibleTo(
    conversation: Record<string, unknown> | null,
  ): Promise<Record<string, unknown> | null> {
    if (conversation === null) return null;
    const { run, audience, viewerId } = this.request;
    const shared = audience === 'shared';
    const userId = shared ? viewerId : run.actorId;
    const view = this.deps.conversationView;
    if (view === null || userId === undefined) {
      return { _id: run.sessionId, messages: [] };
    }
    const owner = String(conversation['initiator']);
    // As the page tells another person's row: either way of naming someone else is enough.
    const foreign = (
      (conversation['messages'] ?? []) as Array<Record<string, unknown>>
    ).filter(
      (row) =>
        (writerOf(row) ?? owner) !== userId ||
        rowAuthorOf(row, owner) !== userId,
    );
    const decided = this.deps.sharedCitations.checksRecords();
    const viewer = {
      authorization: this.request.authorization,
      orgId: run.orgId,
      sessionId: run.sessionId,
      runId: run.runId,
      ...(this.request.requestId !== undefined
        ? { requestId: this.request.requestId }
        : {}),
      surface: 'stream' as const,
    };
    let masked: unknown[] = foreign;
    let checkFailed = false;
    if (decided && foreign.length > 0) {
      const access =
        shared && this.citations !== null
          ? this.citations
          : await this.deps.sharedCitations.decide(
              viewer,
              messageSources(foreign),
            );
      masked = access.messages(foreign);
      checkFailed = access.unavailable;
    }
    if (!shared && foreign.length > 0) {
      // A shared view's frames pass its own artifact check; the actor's own do not.
      const artifacts = await this.deps.sharedArtifacts.decide(
        viewer,
        messageArtifactIds(masked),
      );
      masked = artifacts.messages(masked);
    }
    const byRow = new Map(foreign.map((row, i) => [row, masked[i]]));
    return view(
      { userId, orgId: run.orgId },
      {
        ...conversation,
        messages: (
          (conversation['messages'] ?? []) as Array<Record<string, unknown>>
        ).map((row) => byRow.get(row) ?? row),
      },
      {
        ...(shared || (await this.ownAnswerHidden())
          ? {}
          : { ownAnswer: run.runId }),
        citationsDecided: decided,
        checkFailed,
      },
    );
  }

  /**
   * A shared view decides each artifact version once, before any frame naming it is
   * projected: the card a tool presented, the markers of the finalized answer
   * and, at the end, those of the finished conversation. One batched check
   * per journal read that brings new artifacts.
   */
  private async decideArtifacts(
    events: readonly JournalEvent[],
  ): Promise<void> {
    if (this.request.audience !== 'shared') return;
    const run = this.request.run;
    const named: MarkerArtifactRef[] = [];
    for (const event of events) {
      if (event.runId !== run.runId) continue;
      if (event.type === ARTIFACT_PRESENTED) {
        const ref = cardArtifactRef(event.data);
        if (ref !== undefined) named.push(ref);
      }
      named.push(...markerArtifactRefs(event.data?.['answer']));
    }
    named.push(
      ...messageArtifactRefs(this.finished?.conversation?.['messages']),
    );
    // A later version than the one decided is asked about again: it is judged by its own sources.
    const fresh = named.filter(
      (ref) => !this.decidedArtifacts.has(artifactVersionKey(ref)),
    );
    if (fresh.length === 0) return;
    for (const ref of fresh) this.decidedArtifacts.add(artifactVersionKey(ref));
    const decided = await this.deps.sharedArtifacts.decide(
      {
        authorization: this.request.authorization,
        orgId: run.orgId,
        sessionId: run.sessionId,
        runId: run.runId,
        ...(this.request.requestId !== undefined
          ? { requestId: this.request.requestId }
          : {}),
        surface: 'stream',
      },
      fresh.map((ref) => ref.artifactId),
    );
    this.artifacts = this.artifacts.with(decided);
  }

  /**
   * A projector rebuilt from the journal (and the LiveBus's retained deltas)
   * as of the frame `cursorId`, and the frames after it. Reconnects (L-1, L-2)
   * and a client falling behind (L-4) both go through here, so what follows an
   * ended message depends only on the id the client has, never on how it
   * got there.
   */
  private async rebuild(
    cursorId: string | null,
    options: ReplayOptions,
  ): Promise<{
    frames: ProjectedFrame[];
    cursor: StreamCursor | null;
    journalEvents: number;
    retainedDeltas: number;
    busCursor: string;
    livebus: 'redis' | 'none' | 'unavailable';
  }> {
    const run = this.request.run;
    const cursor = parseStreamId(cursorId ?? undefined);
    let events = await this.readJournal(0);
    let retained: LiveDelta[] = [];
    let busCursor = '';
    let livebus: 'redis' | 'none' | 'unavailable' =
      this.deps.liveBus === null ? 'none' : 'redis';
    // The retained deltas are the answer's text: none when the chat hides it.
    if (this.deps.liveBus !== null && !this.silent) {
      try {
        const read = await this.deps.liveBus.read(run.runId);
        retained = read.deltas;
        busCursor = read.cursor;
        await this.refreshCited(retained);
        const unseen = citedIn(retained).filter(
          (citation) => this.live?.reason(citation) !== undefined,
        );
        if (!this.opened && this.live !== null && unseen.length > 0) {
          await this.live.confirm(unseen);
          this.held = this.live.held;
        }
        // eslint-disable-next-line @typescript-eslint/no-unnecessary-condition -- a check awaited above can change it
        if (this.silent) {
          // Lost on what the bus kept: nothing read before that is shown either.
          events = hiddenRunEvents(events);
          retained = [];
          this.lastCited = [];
        }
      } catch (error) {
        livebus = 'unavailable';
        this.liveBusDown(error);
      }
    }
    if (this.held) {
      // The client stays where it is: what comes after it is sent once a check answers.
      this.projector = this.newProjector(cursor?.position ?? null);
      return {
        frames: this.projector.begin(),
        cursor,
        journalEvents: events.length,
        retainedDeltas: 0,
        busCursor,
        livebus,
      };
    }
    this.opened = true;
    const plan = planReplay(run.runId, events, retained, cursor, options);
    this.projector = this.newProjector(plan.resumeAfter);
    this.projector.restoreLost(plan.lostMessages);
    const frames = this.projector.begin();
    if (plan.lost !== null) {
      if (options.forceLost !== true) {
        this.deps.logger.info(
          'projection.buffer_expired',
          harnessLogMeta('projection.buffer_expired', {
            ...this.fields(),
            fence: plan.lost.fence,
            modelAttempt: plan.lost.attempt,
            n: plan.lost.n,
            choice: plan.lost.endSent
              ? 'continue_after_sent_end'
              : 'restart_message_from_journal',
          }),
        );
      }
      frames.push(
        ...this.projector.abandon(
          plan.lost,
          plan.lost.endSent || cursorId === null
            ? 'already_sent'
            : { sentAfter: positionalId(cursorId) },
        ),
      );
    }
    for (const step of plan.steps) {
      frames.push(
        ...('journal' in step
          ? this.projector.project(step.journal)
          : this.projector.delta(step.delta)),
      );
    }
    return {
      frames,
      cursor,
      journalEvents: events.length,
      retainedDeltas: retained.length,
      busCursor,
      livebus,
    };
  }

  private newProjector(resumeAfter: StreamPosition | null): RunProjector {
    const run = this.request.run;
    return new RunProjector(
      {
        runId: run.runId,
        sessionId: run.sessionId,
        conversationId: run.sessionId,
        ...(this.request.title !== undefined
          ? { title: this.request.title }
          : {}),
        // A child's goal was written by the run that asked it, from what that one read: hidden with its answer.
        goal:
          this.silent && run.parent !== undefined
            ? ''
            : typedQuestion(run.input?.query ?? ''),
        audience: this.request.audience,
        // Only the owner's own client words a failure itself; every other audience keeps the legacy frame.
        ...(this.request.frames !== undefined &&
        this.request.audience === 'owner'
          ? { frames: this.request.frames }
          : {}),
        ...(run.parent !== undefined ? { parentRunId: run.parent.runId } : {}),
        ...(run.status === 'queued' && run.attempts === 0
          ? { queuedAt: new Date(run.createdAt).toISOString() }
          : {}),
        citations: () => this.citations ?? CitationAccess.denyRecords(),
        owner: () => this.owner,
        artifacts: () => this.artifacts,
        answer: () => this.answer,
        measurementFrames: () => this.measurementFrames === true,
      },
      resumeAfter,
      {
        fenceDropped: (fence, current) => {
          this.fenceDropped(fence, current);
        },
        deltaGap: (fence, attempt, expected, got) => {
          this.deps.logger.debug(
            'projection.delta_gap',
            harnessLogMeta('projection.delta_gap', {
              ...this.fields(),
              fence,
              modelAttempt: attempt,
              expected,
              got,
            }),
          );
        },
      },
    );
  }

  private async catchUp(): Promise<void> {
    const run = this.request.run;
    const lastEventId = this.request.lastEventId ?? null;
    const rebuilt = await this.rebuild(lastEventId, {});
    // The client may leave during any wait: nothing is followed for it after that.
    if (this.closed) return;
    const { cursor, frames, busCursor, livebus } = rebuilt;
    if (cursor !== null) {
      this.lastSentId = lastEventId;
      this.stated = cursor.stated;
    }
    // Before the first frame: every id names the cards this client holds.
    if (this.request.audience === 'owner') {
      this.children = new ChildInteractions(
        (childRunId, after) => this.readRunJournal(childRunId, after),
        run.runId,
        cursor?.held,
      );
    }
    this.deps.logger.info(
      'projection.subscribe',
      harnessLogMeta('projection.subscribe', {
        ...this.fields(),
        resume:
          cursor === null
            ? 'fresh'
            : cursor.abandoned === true
              ? 'after_end'
              : cursor.kind === 'j'
                ? 'journal'
                : 'delta',
        seq: cursor?.position.seq ?? null,
        livebus,
        journalEvents: rebuilt.journalEvents,
        retainedDeltas: rebuilt.retainedDeltas,
      }),
    );
    this.send(frames);
    if (this.held) this.hold();
    else await this.follow(busCursor, livebus);
  }

  /**
   * Says why nothing of the answer shows, and waits: for a check that answers (`onOpen`, `onLost`), the run's end, or
   * the card a stream ends at that can't show it.
   */
  private hold(): void {
    this.sayUnconfirmed(true);
    const { orgId, runId } = this.request.run;
    const look = (committed?: number): void => {
      this.enqueue(async () => {
        if (!this.held) return;
        const events = await this.readRunJournal(runId, 0, committed);
        const ended = events.some(
          (event) => event.runId === runId && TERMINAL_EVENTS.has(event.type),
        );
        this.parked = parkedAfter(events, runId);
        if (ended) await this.release();
        else await this.handOffIfAwaiting();
      });
    };
    this.tailSub = this.deps.tail.watch(orgId, runId, look);
    look();
  }

  /** Reads the run from its start again, and goes on from where the client is unless that read is held too. */
  private async release(): Promise<void> {
    if (!this.held || this.closed) return;
    const { frames, busCursor, livebus } = await this.rebuild(
      this.lastSentId,
      {},
    );
    // eslint-disable-next-line @typescript-eslint/no-unnecessary-condition -- a check awaited above can change it
    if (this.held || this.closed) return;
    this.tailSub?.close();
    this.sayUnconfirmed(false);
    this.send(frames);
    await this.follow(busCursor, livebus);
  }

  private sayUnconfirmed(is: boolean): void {
    if (this.request.audience !== 'owner') return;
    const path = '/answerHidden';
    this.sendState([
      {
        frame: {
          type: AGUI.STATE_DELTA,
          runId: this.request.run.runId,
          delta: [
            is
              ? { op: 'add', path, value: UNCONFIRMED }
              : { op: 'remove', path },
          ],
        },
        held: this.children?.held() ?? [],
      },
    ]);
  }

  /** Follows the run on from the first read. */
  private async follow(
    busCursor: string,
    livebus: 'redis' | 'none' | 'unavailable',
  ): Promise<void> {
    const run = this.request.run;
    if ((await this.finishIfTerminal()) || this.closed) return;
    this.pushCost();
    this.followChildren();
    this.journalSub = this.deps.runJournal.follow(
      run.orgId,
      run.runId,
      () => this.projector.journalSeq,
      (events) => {
        this.enqueue(async () => {
          // As `pull`: a step before this one may have read further, and what these say of the run is old then.
          if ((events.at(-1)?.seq ?? 0) <= this.projector.journalSeq) return;
          await this.take(await this.decided(events, false));
        }, events);
      },
    );
    this.tailSub = this.deps.tail.watch(run.orgId, run.runId, (seq) => {
      this.enqueue(() => this.pull(seq));
    });
    if (this.deps.liveBus !== null && livebus === 'redis') {
      this.busSub = this.deps.liveBus.follow(
        run.runId,
        busCursor,
        (deltas) => {
          this.enqueue(async () => {
            if (deltas.some((delta) => this.projector.startsMessage(delta))) {
              await this.pull();
            }
            await this.refreshCited(deltas);
            this.onDeltas(deltas);
          }, deltas);
        },
        (error) => {
          this.enqueue(() => Promise.resolve(this.liveBusDown(error)));
        },
      );
    }
    // Anything committed between the first read and the watch.
    await this.pull();
  }

  /** Asks about the sources `deltas` name, where that is due. */
  private async refreshCited(deltas: readonly LiveDelta[]): Promise<void> {
    const cited = citedIn(deltas);
    if (deltas.length > 0) await this.live?.ready();
    await this.live?.refresh(cited);
    // The first read is held instead, and says so (`confirm`).
    if (this.opened) await this.passes();
    if (cited.length > 0 && !this.silent) this.lastCited = cited;
  }

  /** `committed`: the seq a tail signal named; one this stream has projected needs no read. */
  private async pull(committed?: number): Promise<void> {
    if (committed !== undefined && committed <= this.projector.journalSeq) {
      return;
    }
    await this.take(
      await this.readJournal(this.projector.journalSeq, committed),
    );
  }

  /** Projects the events of `events` this stream has not projected yet. */
  private async take(events: readonly JournalEvent[]): Promise<void> {
    const after = this.projector.journalSeq;
    const fresh = events.filter((event) => event.seq > after);
    if (fresh.length > 0) {
      this.send(this.projector.project(fresh));
      this.followChildren();
      this.cost?.tick();
    }
    await this.finishIfTerminal();
  }

  /**
   * C10.05 (WP-100): the owner's client that reads the outcome frames gets the run's spend as the ledger moves, as
   * a state frame (placed after the last positional frame, never replayed by a resume: the next read says it).
   */
  private pushCost(): void {
    const spend = this.deps.spend;
    if (
      spend === null ||
      this.request.audience !== 'owner' ||
      !servesOutcomeFrames(this.request.frames)
    ) {
      return;
    }
    const run = this.request.run;
    this.cost = new CostPush({
      runId: run.runId,
      read: () => spend.read(run),
      schedule: (step) => {
        this.enqueue(step);
      },
      send: (frame) => {
        this.sendState([{ frame, held: this.children?.held() ?? [] }]);
      },
      failed: (error) => {
        this.deps.logger.debug(
          'projection.cost_unread',
          harnessLogMeta('projection.cost_unread', {
            ...this.fields(),
            errorType: error instanceof Error ? error.name : typeof error,
          }),
        );
      },
      ...(this.deps.costPushMs !== undefined
        ? { minMs: this.deps.costPushMs }
        : {}),
    });
    this.cost.tick();
  }

  /** Starts and stops following the children the run has live now (UX3). */
  private followChildren(): void {
    const children = this.children;
    if (children === null || this.silent || this.closed) return;
    const run = this.request.run;
    const { added, removed, settle, frames } = children.track(
      this.projector.children(),
    );
    for (const childRunId of removed) {
      this.childSubs.get(childRunId)?.close();
      this.childSubs.delete(childRunId);
    }
    this.sendState(frames);
    const pullChild = (childRunId: string) => async (): Promise<void> => {
      if (this.live !== null) {
        const batch = new Batch();
        await this.watchChildren(this.live, batch);
        this.waitForUnread(this.live);
        if (batch.saysBefore !== undefined)
          await this.live.ready(batch.saysBefore === 'words');
        if (batch.brings) this.live.brought();
        await this.live.answered();
        if (batch.saysAfter !== undefined)
          await this.live.ready(batch.saysAfter === 'words');
        await this.passes();
      }
      if (this.silent) return;
      const found = await children.pull(childRunId);
      // eslint-disable-next-line @typescript-eslint/no-unnecessary-condition -- a check awaited above can change it
      if (!this.silent) this.sendState(found);
    };
    for (const childRunId of added) {
      this.childSubs.set(
        childRunId,
        this.deps.tail.watch(run.orgId, childRunId, () => {
          this.enqueue(pullChild(childRunId));
          // A child's spend is its parent's too (the ledger tree).
          this.cost?.tick();
        }),
      );
    }
    for (const childRunId of [...added, ...settle]) {
      this.enqueue(pullChild(childRunId));
    }
  }

  /**
   * Frames that say a child's card rather than a journal position: each is
   * placed after the last positional frame (`+n`) and names the cards the
   * client holds once it has it, so a resume from it repeats and drops none.
   */
  private sendState(frames: readonly StateFrame[]): void {
    if (this.lastSentId === null) return;
    const position = positionalId(this.lastSentId);
    for (const { frame, held } of frames) {
      if (this.closed) return;
      this.stated += 1;
      this.write({ id: withChildState(position, held, this.stated), frame });
    }
    this.armHeld();
  }

  /**
   * WP115-FU-2: an ask a held grant covers is drawn with Node's answer; one Node has not answered when its grace
   * ends is drawn then, for the person to decide.
   */
  private armHeld(): void {
    if (this.closed || this.heldTimer !== null) return;
    const projector = this.projector as RunProjector | undefined;
    const dues = [projector?.heldUntil(), this.children?.heldUntil()].filter(
      (until): until is number => typeof until === 'number',
    );
    if (dues.length === 0) return;
    const timer = spawnDetached(() =>
      setTimeout(
        () => {
          this.heldTimer = null;
          this.enqueue(() => {
            if (this.silent) return Promise.resolve();
            const now = Date.now();
            this.send(this.projector.releaseHeld(now));
            if (this.children !== null) {
              this.sendState(this.children.releaseHeld(now));
            }
            this.armHeld();
            return Promise.resolve();
          });
        },
        Math.max(0, Math.min(...dues) - Date.now()),
      ),
    );
    timer.unref();
    this.heldTimer = timer;
  }

  private onDeltas(deltas: LiveDelta[]): void {
    // A queued rebuild re-reads everything retained, these included. A hidden answer's words are never sent.
    if (this.resyncing || this.silent) return;
    for (const delta of deltas) {
      if (this.congested) {
        this.resync();
        return;
      }
      this.send(this.projector.delta(delta));
    }
  }

  /**
   * The client is not keeping up (L-4): stop streaming deltas and end the
   * message it has; the journal restarts it whole when the model responds.
   * The worker never waits for any of this.
   */
  private resync(): void {
    if (this.resyncing) return;
    const open = this.projector.openMessage;
    if (open === null) return;
    this.resyncing = true;
    this.deps.logger.warn(
      'projection.overflow_resync',
      harnessLogMeta('projection.overflow_resync', {
        ...this.fields(),
        fence: open.fence,
        modelAttempt: open.attempt,
        n: open.n,
        pendingBytes: this.sink.pending,
        choice: 'restart_message_from_journal',
      }),
    );
    this.enqueue(async () => {
      const { frames } = await this.rebuild(this.lastSentId, {
        forceLost: true,
      });
      this.resyncing = false;
      this.send(frames, true);
      await this.finishIfTerminal();
    });
  }

  private liveBusDown(error: unknown): void {
    dependencyHealth.report('kv');
    this.busSub?.close();
    this.busSub = null;
    this.deps.logger.warn(
      'projection.livebus_unavailable',
      harnessLogMeta('projection.livebus_unavailable', {
        ...this.fields(),
        errorType: error instanceof Error ? error.name : typeof error,
        choice: 'journal_only',
      }),
    );
  }

  private fenceDropped(fence: number, current: number): void {
    if (this.droppedFences.has(fence)) return;
    this.droppedFences.add(fence);
    this.deps.logger.info(
      'projection.fence_dropped',
      harnessLogMeta('projection.fence_dropped', {
        ...this.fields(),
        staleFence: fence,
        currentFence: current,
        reason: 'lower_fence',
      }),
    );
  }

  private send(frames: ProjectedFrame[], force = false): void {
    for (const frame of frames) {
      if (this.closed) return;
      // A queued rebuild regenerates everything after the last frame written.
      if (!force && this.resyncing) continue;
      if (!force && this.congested && frame.id.startsWith('d:')) {
        this.resync();
        continue;
      }
      this.stated = 0;
      this.write(
        this.children === null
          ? frame
          : { ...frame, id: withChildState(frame.id, this.children.held()) },
      );
    }
    this.armHeld();
  }

  private write(frame: ProjectedFrame): void {
    this.frames += 1;
    this.lastSentId = frame.id;
    if (
      !this.sink.write(formatSseFrame(frame)) &&
      this.sink.pending >= MAX_UNSENT_BYTES
    )
      this.congested = true;
  }

  /** Whether this audience can't show a card. */
  private get handsOff(): boolean {
    const { audience } = this.request;
    return audience !== 'owner' && AUDIENCE_VIEWS[audience].handsOff;
  }

  /**
   * Whether the run left the card since this stream read it, as it can while a check is slow. Only that is taken from
   * what is read here: the step that brings the same events judges and shows them. A read that fails says no.
   */
  private async hasGoneOn(): Promise<boolean> {
    const { runId } = this.request.run;
    try {
      const since = await this.readRunJournal(runId, this.projector.journalSeq);
      return !parkedAfter(since, runId, true);
    } catch {
      return false;
    }
  }

  /** D-MCP-ASK, D-SLACK-ASK: an audience that cannot show a card ends its stream where the run waits on one. */
  private async handOffIfAwaiting(): Promise<boolean> {
    // A withheld answer's card is in no frame.
    const isParked = this.silent && this.parked;
    if (
      !this.handsOff ||
      this.projector.terminal !== null ||
      !(this.projector.awaitingApproval || isParked)
    ) {
      return false;
    }
    const run = this.request.run;
    const conversation = (await this.visible(
      await this.deps.conversations.finishedConversation(run),
    )) ?? {
      _id: run.sessionId,
      messages: [],
    };
    // Last: the checks above take their time too.
    if (await this.hasGoneOn()) return false;
    this.send(
      this.projector.handOff(conversation, {
        requestId: this.request.requestId ?? run.runId,
        timestamp: new Date().toISOString(),
        link: conversationLink(run.sessionId, run.agentKey),
      }),
      true,
    );
    this.deps.logger.info(
      'projection.finished',
      harnessLogMeta('projection.finished', {
        ...this.fields(),
        terminal: 'awaiting_approval',
        code: null,
        frames: this.frames,
      }),
    );
    this.sink.end();
    this.close('awaiting_approval');
    return true;
  }

  private async finishIfTerminal(): Promise<boolean> {
    if (this.resyncing) return false;
    if (await this.handOffIfAwaiting()) return true;
    const terminal = this.projector.terminal;
    if (terminal === null) return false;
    const run = this.request.run;
    // WP100-FU-5: the run's last step is charged before the client hears the run ended.
    await this.cost?.final();
    if (terminal.kind === 'finished') {
      const conversation =
        this.finished !== null
          ? this.finished.conversation
          : await this.visible(
              await this.deps.conversations.finishedConversation(run),
            );
      if (conversation === null) {
        this.deps.logger.error(
          'projection.conversation_missing',
          harnessLogMeta('projection.conversation_missing', {
            ...this.fields(),
            reason: 'finished_run_has_no_conversation',
          }),
        );
        this.send(
          this.projector.fail(
            'save_error',
            'The conversation could not be loaded.',
          ),
          true,
        );
      } else {
        this.send(
          this.projector.finish(conversation, {
            requestId: this.request.requestId ?? run.runId,
            timestamp: new Date().toISOString(),
            duration: Math.max(0, run.updatedAt - run.createdAt),
          }),
          true,
        );
      }
    }
    this.deps.logger.info(
      'projection.finished',
      harnessLogMeta('projection.finished', {
        ...this.fields(),
        terminal: terminal.kind,
        code: terminal.kind === 'error' ? terminal.code : null,
        frames: this.frames,
      }),
    );
    this.sink.end();
    this.close('terminal');
    return true;
  }
}
