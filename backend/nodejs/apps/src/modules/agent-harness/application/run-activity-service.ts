import { SharedCitationService } from './shared-citations';
import { CitationAccess } from '../projection/citation-access';
import {
  OwnerRecords,
  ownerSources,
  RunReads,
} from '../projection/owner-records';
import type { PipeshubCommandFinishedEvent } from '../contracts/generated/ext/pipeshub/events/x-pipeshub-command-finished';
import {
  ActivityPanelDisabledError,
  HarnessNotFoundError,
  JournalPayloadMissingError,
} from '../domain/errors';
import {
  HarnessRun,
  RunStatus,
  childOf,
  TERMINAL_RUN_STATUSES,
} from '../domain/execution';
import { Followup, textFollowups } from '../domain/followups';
import { ActivityPanelSetting } from '../ports/activity-panel';
import { SessionExecutionScope } from '../ports/chat-session-repository';
import { JournalStore } from '../ports/journal-store';
import { JournalTail, JournalTailSubscription } from '../ports/journal-tail';
import { LiveBus, LiveBusSubscription } from '../ports/live-bus';
import {
  ActivityCommand,
  ActivityFold,
  ActivityFrame,
  ActivityStepDetail,
  ActivityView,
  applyLive,
  emptyActivity,
  mergeLive,
  withoutHiddenOutput,
  stepDetail,
} from '../projection/activity';
import { SSE_HEARTBEAT } from '../projection/frames';
import { LiveSources, watchRequestAgain } from '../projection/live-sources';
import type { FrameSink } from '../projection/stream-service';
import { foldTimeline, inlineContent } from '../projection/timeline';
import { RunReader } from './harness-authority';
import {
  harnessLogMeta,
  HarnessLogger,
  runLogFields,
  silentHarnessLogger,
} from './harness-log';
import { JournalService } from './journal-service';
import { RunContentService } from './run-content-service';
import { readRunEvents } from './run-timeline-service';
import { SessionRunService } from './session-run-service';
import {
  hiddenRunEvents,
  OwnRunViews,
  type RunningSources,
} from './own-answers';
import { detachedInterval } from '../../../libs/context/orgContext';

const HEARTBEAT_MS = 15_000;
const COMMAND_FINISHED = 'x.pipeshub.command.finished';
const ENDED: ReadonlySet<ActivityView['status']> = new Set([
  'completed',
  'failed',
  'cancelled',
]);

export interface RunActivityDependencies {
  runs: Pick<SessionRunService, 'streamAccess'>;
  /** Re-read on each journal advance: a snapshot's status is the run's now. */
  executions: RunReader;
  journal: Pick<JournalStore<unknown>, 'readRun'>;
  journals: Pick<JournalService, 'resolve'>;
  tail: JournalTail;
  /** The activity bus; absent: snapshots from the journal only (AP-8). */
  bus: LiveBus<ActivityFrame> | null;
  setting: ActivityPanelSetting;
  content: Pick<RunContentService, 'read'>;
  /** Decides the owner's access to what an opened step's call read; absent: every record is hidden. */
  citations?: Pick<SharedCitationService, 'decide'>;
  /** Whether a run still shows its actor what it did, and what one still going rests on; absent: always. */
  ownRuns?: Pick<OwnRunViews, 'hidden'> &
    Partial<Pick<OwnRunViews, 'runningSources' | 'requestOf'>>;
  logger?: HarnessLogger;
  heartbeatMs?: number;
}

export interface ActivityStreamHandle {
  close(reason?: string): void;
  /** Settles when the stream ended (the run ended, or the client left). */
  readonly done: Promise<void>;
}

/**
 * The activity panel (UX5): what the run's owner's run did in its sandbox,
 * as a snapshot followed by deltas. Only the run's actor sees it, exactly as
 * only they see tool arguments and output on the chat stream (PRJ-09);
 * anyone else, and every caller while the org's Labs flag is off, is told
 * the run is not found.
 */
export class RunActivityService {
  private readonly logger: HarnessLogger;
  private readonly heartbeatMs: number;

  constructor(private readonly deps: RunActivityDependencies) {
    this.logger = deps.logger ?? silentHarnessLogger;
    this.heartbeatMs = deps.heartbeatMs ?? HEARTBEAT_MS;
  }

  async authorize(
    scope: SessionExecutionScope,
    runId: string,
  ): Promise<HarnessRun> {
    if (!(await this.deps.setting.enabled(scope.orgId))) {
      throw new ActivityPanelDisabledError();
    }
    const { run, access } = await this.deps.runs.streamAccess(scope, runId);
    if (access.audience !== 'owner') throw new HarnessNotFoundError();
    return run;
  }

  /** The run a step or a log is read of; not found once the chat hides its answer, which was made from them. */
  private async shownRun(
    scope: SessionExecutionScope,
    runId: string,
  ): Promise<HarnessRun> {
    const run = await this.authorize(scope, runId);
    if ((await this.deps.ownRuns?.hidden(run)) === true) {
      throw new HarnessNotFoundError();
    }
    return run;
  }

  /** Streams to `sink` until the run ends or `close`; `run` came from `authorize`. `authorization`: the owner's own. */
  stream(
    run: HarnessRun,
    sink: FrameSink,
    requestId?: string,
    authorization?: string,
  ): ActivityStreamHandle {
    return new ActivityStream(
      this.deps,
      this.logger,
      this.heartbeatMs,
      run,
      sink,
      requestId,
      authorization,
    ).start();
  }

  /**
   * One step's detail (ACTRESULTS): what the chat's step shows of the call, read when the panel opens it, so the
   * snapshot never carries results; not found when the run has no such step.
   */
  async step(
    scope: SessionExecutionScope,
    runId: string,
    toolCallId: string,
    viewer: { authorization?: string; requestId?: string } = {},
  ): Promise<ActivityStepDetail> {
    const run = await this.shownRun(scope, runId);
    const events = await readRunEvents(
      this.deps.journal,
      this.deps.journals,
      run,
      0,
    );
    const detail = stepDetail(foldTimeline(events, runId), toolCallId);
    if (detail === null) throw new HarnessNotFoundError();
    // The result is shown only while the owner can still read every record the call read, as a conversation read
    // judges its answers; a check that cannot be made withholds it.
    const reads = new RunReads();
    const read = reads.add(events, runId);
    if (read.length === 0) return detail;
    const owner = await ownerRecordsOf(this.deps, run, viewer, reads, read);
    return owner.step(toolCallId, detail);
  }

  /** A finished command's full, redacted output; not found when it has none. */
  async log(
    scope: SessionExecutionScope,
    runId: string,
    commandId: string,
  ): Promise<Buffer> {
    const run = await this.shownRun(scope, runId);
    const events = await readRunEvents(
      this.deps.journal,
      this.deps.journals,
      run,
      0,
    );
    const record = events
      .filter(
        (event) => event.type === COMMAND_FINISHED && event.runId === runId,
      )
      .map((event) => event.data as PipeshubCommandFinishedEvent['data'])
      .reverse()
      .find((data) => data.commandId === commandId);
    if (record?.log === undefined) throw new HarnessNotFoundError();
    // C4.10 `ui.terminal` off: the run's command output is never sent, its full log included.
    if (foldTimeline(events, runId).display?.terminal === false) {
      throw new HarnessNotFoundError();
    }
    const inline = inlineContent(record.log);
    if (inline !== null) return Buffer.from(inline, 'utf8');
    try {
      return await this.deps.content.read(run, record.log.ref);
    } catch (error) {
      if (error instanceof JournalPayloadMissingError) {
        throw new HarnessNotFoundError();
      }
      throw error;
    }
  }
}

/** The owner's access to what `read` names, the run's calls judged by it; no decider or a failed check hides records. */
async function ownerRecordsOf(
  deps: RunActivityDependencies,
  run: HarnessRun,
  viewer: { authorization?: string; requestId?: string },
  reads: RunReads,
  read: readonly unknown[],
): Promise<OwnerRecords> {
  const access =
    deps.citations === undefined
      ? CitationAccess.denyRecords(true)
      : await deps.citations.decide(
          {
            authorization: viewer.authorization,
            orgId: run.orgId,
            sessionId: run.sessionId,
            runId: run.runId,
            ...(viewer.requestId !== undefined
              ? { requestId: viewer.requestId }
              : {}),
            surface: 'stream',
          },
          ownerSources(read),
        );
  return new OwnerRecords(access, reads);
}

const sseEvent = (name: string, data: unknown): string =>
  `event: ${name}\ndata: ${JSON.stringify(data)}\n\n`;

class ActivityStream implements ActivityStreamHandle {
  private fold: ActivityFold;
  private journalSeq = 0;
  private runStatus: RunStatus;
  private followups: Followup[];
  /** What the activity bus said, folded: merged into every snapshot. */
  private live: ActivityView;
  private current: ActivityView;
  private chain: Promise<void> = Promise.resolve();
  private tailSub: JournalTailSubscription | null = null;
  private busSub: LiveBusSubscription | null = null;
  private heartbeat: NodeJS.Timeout | null = null;
  /** A job's: its request is looked at again by it, until the chat's verdict on that holds here. */
  private requestClock: NodeJS.Timeout | null = null;
  private closed = false;
  /** The client is behind: deltas wait, and one snapshot catches it up on drain. */
  private congested = false;
  private behind = false;
  /** What each call read, and the owner's access to it: a step whose call read what they cannot read has no outcome. */
  private reads = new RunReads();
  private read: unknown[] = [];
  private owner: OwnerRecords | null = null;
  /** What the run rests on while it is going, asked about by the clock. */
  private sources: RunningSources | null = null;
  /** The run has ended and the chat hides its answer: only its ending is sent. */
  private hidden = false;
  /** The answer was judged after the run ended, which is the last time. */
  private endJudged = false;
  /** A copy of the panel waits for a check; `hasMore`: more came since, so another is made after it. */
  private isWaiting = false;
  private hasMore = false;
  private resolveDone!: () => void;
  readonly done: Promise<void>;

  constructor(
    private readonly deps: RunActivityDependencies,
    private readonly logger: HarnessLogger,
    private readonly heartbeatMs: number,
    private readonly run: HarnessRun,
    private readonly sink: FrameSink,
    private readonly requestId?: string,
    private readonly authorization?: string,
  ) {
    this.runStatus = run.status;
    this.followups = textFollowups(run.followups);
    this.live = emptyActivity(run.runId);
    this.current = this.live;
    this.fold = this.newFold();
    this.done = new Promise((resolve) => {
      this.resolveDone = resolve;
    });
  }

  private newFold(): ActivityFold {
    return new ActivityFold({
      runId: this.run.runId,
      journalOutput: this.deps.bus === null,
    });
  }

  private fields(): Record<string, string | number | null> {
    return { ...runLogFields(this.run), requestId: this.requestId ?? null };
  }

  start(): this {
    this.enqueue(() => this.catchUp());
    this.heartbeat = detachedInterval(() => {
      if (!this.closed) this.sink.write(SSE_HEARTBEAT);
    }, this.heartbeatMs);
    this.sink.onDrain(() => {
      this.congested = false;
      if (this.behind) {
        this.behind = false;
        this.enqueue(() => {
          this.snapshot();
        });
      }
    });
    return this;
  }

  close(reason = 'client_closed'): void {
    if (this.closed) return;
    this.closed = true;
    this.sources?.live.close();
    this.tailSub?.close();
    this.busSub?.close();
    if (this.heartbeat !== null) clearInterval(this.heartbeat);
    if (this.requestClock !== null) clearInterval(this.requestClock);
    this.logger.info(
      'activity.unsubscribe',
      harnessLogMeta('activity.unsubscribe', {
        ...this.fields(),
        reason,
        status: this.current.status,
      }),
    );
    this.resolveDone();
  }

  private enqueue(step: () => Promise<void> | void): void {
    this.chain = this.chain.then(async () => {
      if (this.closed) return;
      try {
        await step();
      } catch (error) {
        this.logger.error(
          'activity.failed',
          harnessLogMeta('activity.failed', {
            ...this.fields(),
            errorType: error instanceof Error ? error.name : typeof error,
          }),
        );
        this.sink.end();
        this.close('activity_failed');
      }
    });
  }

  private async catchUp(): Promise<void> {
    const run = this.run;
    await this.judgeEnd(run);
    if (!this.endJudged) await this.watchSources(run);
    let cursor = '';
    let bus: 'redis' | 'none' | 'unavailable' =
      this.deps.bus === null ? 'none' : 'redis';
    if (this.deps.bus !== null && !this.hidden) {
      try {
        const retained = await this.deps.bus.read(run.runId);
        this.live = retained.deltas.reduce(applyLive, this.live);
        cursor = retained.cursor;
      } catch (error) {
        bus = 'unavailable';
        this.busDown(error);
      }
    }
    await this.readJournal();
    // The client may have left during a wait: nothing is followed for it then.
    if (this.closed) return;
    this.logger.info(
      'activity.subscribe',
      harnessLogMeta('activity.subscribe', {
        ...this.fields(),
        livebus: bus,
        journalEvents: this.journalSeq,
      }),
    );
    if (this.snapshot()) return;
    this.tailSub = this.deps.tail.watch(run.orgId, run.runId, () => {
      this.enqueue(() => this.pull());
    });
    if (this.deps.bus !== null && bus === 'redis') {
      this.busSub = this.deps.bus.follow(
        run.runId,
        cursor,
        (frames) => {
          this.enqueue(() => this.onFrames(frames));
        },
        (error) => {
          this.enqueue(() => {
            this.busDown(error);
          });
        },
      );
    }
    // Anything committed between the first read and the watch.
    await this.pull();
  }

  /**
   * A run still going shows nothing from when a source it rests on is lost, as if its answer were hidden, nor before a
   * check has said once that all of them are open.
   */
  private async watchSources(run: HarnessRun): Promise<void> {
    const sources = (await this.deps.ownRuns?.runningSources?.(run)) ?? null;
    if (sources === null) {
      // A job that goes on after its request ended, or is gone: the chat's verdict on that answer holds for it already.
      this.hidden =
        childOf(run) !== null &&
        (await this.deps.ownRuns?.hidden(run)) === true;
      return;
    }
    this.sources = sources;
    sources.live.onOpen(() => {
      this.enqueue(async () => {
        if (!this.hidden || this.endJudged || this.sources !== sources) return;
        await sources.read();
        if (await sources.hidden()) return;
        await this.turn(false);
      });
    });
    await sources.read();
    this.hidden = await sources.hidden();
    if (this.closed) sources.live.close();
    sources.live.onLost(() => {
      this.enqueue(async () => {
        if (this.hidden || this.endJudged || this.sources !== sources) return;
        await this.turn(true);
      });
    });
    if (childOf(run) !== null && this.deps.ownRuns?.requestOf && !this.closed)
      this.requestClock = watchRequestAgain(
        (step) => {
          this.enqueue(step);
        },
        () => this.lookAtRequest(run, sources),
      );
  }

  /** Shows the panel from its journal again, `hidden` or not. */
  private async turn(hidden: boolean): Promise<void> {
    this.hidden = hidden;
    const { live } = this;
    this.forget();
    if (!hidden) this.live = live;
    await this.readJournal();
    this.snapshot();
  }

  /**
   * The clock's look at a job's request: what that read since counts here, and once it has ended, or is gone, the
   * chat's verdict on its answer does. Whether nothing more is to look at; a look that fails is made again.
   */
  private async lookAtRequest(
    run: HarnessRun,
    sources: RunningSources,
  ): Promise<boolean> {
    if (this.endJudged) return true;
    let hidden: boolean;
    try {
      const request = (await this.deps.ownRuns?.requestOf?.(run)) ?? null;
      if (request !== null && !TERMINAL_RUN_STATUSES.has(request.status)) {
        if (await sources.readOn()) sources.live.brought();
        return false;
      }
      hidden = (await this.deps.ownRuns?.hidden(run)) === true;
    } catch (error) {
      this.logger.warn(
        'activity.request_unread',
        harnessLogMeta('activity.request_unread', {
          ...this.fields(),
          errorType: error instanceof Error ? error.name : typeof error,
        }),
      );
      return false;
    }
    sources.live.close();
    this.sources = null;
    if (hidden !== this.hidden) await this.turn(hidden);
    return true;
  }

  /** What the panel holds of the run goes: the next snapshot is made from its journal again. */
  private forget(): void {
    this.fold = this.newFold();
    this.live = emptyActivity(this.run.runId);
    this.owner = null;
    this.reads = new RunReads();
    this.read = [];
    this.journalSeq = 0;
  }

  /**
   * Once the run has ended the chat's verdict on its answer holds here too, whatever was lost, or is open again, since
   * it was going.
   */
  private async judgeEnd(run: HarnessRun): Promise<void> {
    if (this.endJudged || !TERMINAL_RUN_STATUSES.has(run.status)) return;
    this.endJudged = true;
    this.sources?.live.close();
    this.hidden = (await this.deps.ownRuns?.hidden(run)) === true;
    if (this.hidden) this.followups = [];
  }

  private async readJournal(): Promise<boolean> {
    const read = await readRunEvents(
      this.deps.journal,
      this.deps.journals,
      this.run,
      this.journalSeq,
    );
    if (read.length === 0) return false;
    // What is shown next waits for this (`waits`).
    if (
      !this.hidden &&
      !this.endJudged &&
      ((await this.sources?.readOn()) === true ||
        read.some(({ type }) => type === 'interaction.resolved'))
    )
      this.sources?.live.brought();
    const events = this.hidden ? hiddenRunEvents(read) : read;
    for (const event of events) this.fold.apply(event);
    const added = this.reads.add(events, this.run.runId);
    if (added.length > 0) {
      this.read.push(...added);
      this.owner = await ownerRecordsOf(
        this.deps,
        this.run,
        {
          ...(this.authorization !== undefined
            ? { authorization: this.authorization }
            : {}),
          ...(this.requestId !== undefined
            ? { requestId: this.requestId }
            : {}),
        },
        this.reads,
        this.read,
      );
    }
    this.journalSeq = read[read.length - 1]?.seq ?? this.journalSeq;
    const now = await this.deps.executions.get(this.run.orgId, this.run.runId);
    if (now !== null) {
      const wasHidden = this.hidden;
      await this.judgeEnd(now);
      if (this.hidden !== wasHidden) {
        this.forget();
        return this.readJournal();
      }
      this.runStatus = now.status;
      this.followups = this.hidden ? [] : textFollowups(now.followups);
    }
    return true;
  }

  private async pull(): Promise<void> {
    if (await this.readJournal()) this.snapshot();
  }

  /** What the running answer rests on, asked about by the clock; none once the chat's verdict on it counts. */
  private get asked(): LiveSources | undefined {
    return this.endJudged ? undefined : this.sources?.live;
  }

  /**
   * What anything made of the run now waits for, as its words in the chat do; undefined when it may go. It never fails:
   * a check that does is one with no answer, and what waits goes on waiting.
   */
  private waits(): Promise<void> | undefined {
    const { asked } = this;
    if (asked === undefined) return undefined;
    const { mark } = asked;
    const ready = asked.ready();
    return ready === undefined
      ? asked.passes(mark)
      : ready.then(() => asked.passes(mark));
  }

  /**
   * Shows the panel as it is now, or, when that has to `wait` for a check, as a copy that goes once one answers. One
   * copy waits at a time and what comes meanwhile is folded into the next, so no more is kept than two panels hold.
   * True when it has the run's end: `end` follows, and the stream closes.
   */
  private snapshot(wait?: Promise<void>): boolean {
    const asked = this.hidden ? undefined : this.asked;
    if (this.isWaiting) this.hasMore = true;
    // Lost: what `onLost` queued empties the panel.
    if (asked !== undefined && (this.isWaiting || asked.silenced)) return false;
    const view = withoutHiddenOutput(
      mergeLive(
        this.fold.view(this.runStatus, this.followups),
        this.hidden ? emptyActivity(this.run.runId) : this.live,
      ),
    );
    this.current = this.owned(view);
    const open = asked === undefined ? undefined : (wait ?? this.waits());
    if (open === undefined) return this.send(this.current);
    this.isWaiting = true;
    const copy = structuredClone(view);
    void open.then(() => {
      this.enqueue(() => {
        const { hasMore } = this;
        this.isWaiting = this.hasMore = false;
        // A lost source drops the whole copy and empties the panel, whatever part of it named that source.
        if (this.hidden || this.asked?.silenced === true) return;
        if (!this.send(this.owned(copy)) && hasMore) this.snapshot();
      });
    });
    return false;
  }

  /** `view` with no outcome of a step whose call read what its owner can't read now, while the run itself still shows. */
  private owned(view: ActivityView): ActivityView {
    const { owner } = this;
    return owner === null
      ? view
      : { ...view, tools: view.tools.map((tool) => owner.tool(tool)) };
  }

  private send(view: ActivityView): boolean {
    this.write('snapshot', view, true);
    if (!ENDED.has(view.status)) return false;
    this.write('end', { status: view.status }, true);
    this.sink.end();
    this.close('run_ended');
    return true;
  }

  private async onFrames(frames: readonly ActivityFrame[]): Promise<void> {
    // C4.10 `ui.terminal`: a command's output may only be sent once the run's pinned spec is folded, so a frame
    // that overtook the claim's commit waits for the journal; a run whose journal pins no spec shows it.
    if (
      this.fold.display === undefined &&
      frames.some((frame) => frame.kind === 'command_output')
    ) {
      await this.readJournal();
      if ((this.hidden || this.endJudged) && this.snapshot()) return;
    }
    const wait = this.hidden || this.isWaiting ? undefined : this.waits();
    if (
      this.hidden ||
      this.isWaiting ||
      wait !== undefined ||
      this.asked?.silenced === true
    ) {
      // Kept for when a check opens the run; no snapshot has it before.
      this.live = frames.reduce(applyLive, this.live);
      if (!this.hidden) this.snapshot(wait);
      return;
    }
    for (const frame of frames) {
      this.live = applyLive(this.live, frame);
      const before = this.current;
      this.current = applyLive(before, frame);
      if (this.current === before) continue;
      const commandId = frame.data['commandId'] as string;
      if (frame.kind === 'command_output') {
        // C4.10: output is sent only once the pin is folded and shows the terminal; the next snapshot, hidden
        // or not, carries what was held back.
        if (this.fold.display?.terminal !== false)
          this.write('output', outputOf(frame));
        else this.current = before;
        continue;
      }
      const command = this.current.commands.find(
        (c) => c.commandId === commandId,
      );
      if (command !== undefined) this.write('command', command);
    }
  }

  private busDown(error: unknown): void {
    this.busSub?.close();
    this.busSub = null;
    this.logger.warn(
      'activity.livebus_unavailable',
      harnessLogMeta('activity.livebus_unavailable', {
        ...this.fields(),
        errorType: error instanceof Error ? error.name : typeof error,
        choice: 'journal_only',
      }),
    );
  }

  /** A delta to a client that is behind is dropped; the snapshot on drain carries it. */
  private write(name: string, data: unknown, whole = false): void {
    if (this.closed) return;
    if (this.congested && !whole) {
      this.behind = true;
      return;
    }
    if (!this.sink.write(sseEvent(name, data))) this.congested = true;
  }
}

function outputOf(frame: ActivityFrame): Pick<ActivityCommand, 'commandId'> & {
  stream: 'stdout' | 'stderr';
  text?: string;
  dropped?: number;
} {
  const data = frame.data;
  const text = data['text'];
  return {
    commandId: data['commandId'] as string,
    stream: data['stream'] === 'stderr' ? 'stderr' : 'stdout',
    ...(typeof text === 'string'
      ? { text }
      : { dropped: data['dropped'] as number }),
  };
}
