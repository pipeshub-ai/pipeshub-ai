import type { JournalEvent } from '../domain/journal';
import { ANSWER_FINALIZED } from '../domain/journal-record-redaction';
import {
  childOf,
  HarnessRun,
  TERMINAL_RUN_STATUSES,
} from '../domain/execution';
import {
  LiveSources,
  type OwnBroughtCheck,
  type OwnSourceCheck,
} from '../projection/live-sources';
import {
  broughtInRun,
  readAsAgentBy,
  readByActor,
  readForOthers,
  RunJournals,
} from '../projection/run-sources';
import { RunReader } from './harness-authority';

/** The answers of a person's own finished runs, by the root run that wrote each. */
export interface OwnAnswers {
  orgId: string;
  userId: string;
  answers: ReadonlyArray<{
    sessionId: string;
    runId: string;
    /** The agent whose chat it is, if any: its answers are judged as that chat judges them. */
    agentKey?: string;
  }>;
}

/** Run ids by what their chat does with the answer; one that is in neither set is hidden, or could not be checked. */
export interface OwnAnswerVerdicts {
  shown: ReadonlySet<string>;
  /** The chat holds no answer of the run: it was regenerated, or never had one. */
  absent: ReadonlySet<string>;
  /** Not shown only because the check could not be made now: asked again, it may be. */
  unconfirmed?: ReadonlySet<string>;
}

/** The conversation module's check of which of these answers their chat shows the person now. */
export type OwnAnswerCheck = (
  answers: OwnAnswers,
) => Promise<OwnAnswerVerdicts>;

const NOTHING_CONFIRMED: OwnAnswerVerdicts = {
  shown: new Set(),
  absent: new Set(),
};

/** Parents above a run, at most (children are capped far below it). */
const MAX_PARENTS = 16;

type RunRef = Pick<
  HarnessRun,
  | 'orgId'
  | 'runId'
  | 'sessionId'
  | 'actorId'
  | 'agentKey'
  | 'status'
  | 'parent'
  | 'sourcesGiven'
>;

/** How long a view of a run still going waits for its check. */
export const VIEW_WAIT_MS = 2000;

/** What a run still going is judged by. */
export interface RunningRuns {
  readJournal(
    run: Pick<HarnessRun, 'orgId' | 'runId'>,
    after: number,
  ): Promise<JournalEvent[]>;
  /** Looked up at each read; none bound: nothing is hidden. */
  check(): OwnSourceCheck | undefined;
  /** What the asker brought to the chat; asked only where a run reads as a service agent. */
  brought?(): OwnBroughtCheck | undefined;
}

/** Records in the shape a check of citations reads them. */
const citing = (recordIds: readonly string[]): unknown[] =>
  recordIds.map((recordId) => ({ metadata: { recordId } }));

/** What a run still going rests on, for its actor: what its root run and all the runs below that read or were given. */
export class RunningSources {
  readonly live: LiveSources;
  private readonly journals: RunJournals;

  /** Who is asked about: the run's actor when no other `viewerId` is given. */
  readonly userId: string;
  private readonly forOthers: boolean;
  /** What the run read as a service agent: the asker's to lose only where they brought it. */
  private readonly agentRead = new Set<string>();
  private readonly broughtNow = new Set<string>();

  constructor(
    private readonly root: RunRef,
    private readonly running: RunningRuns,
    check: OwnSourceCheck,
    viewerId?: string,
  ) {
    const { orgId } = root;
    const userId = viewerId ?? root.actorId;
    this.userId = userId;
    this.live = new LiveSources((recordIds, again) =>
      check({ orgId, userId, recordIds, ...(again && { again }) }),
    );
    this.live.watchGiven(root.sourcesGiven);
    // Someone else's view of it counts what a finished answer counts for them: what was read or picked unused too.
    this.forOthers = userId !== root.actorId;
    const given = root.sourcesGiven;
    if (this.forOthers && given !== undefined) {
      this.live.watch([...(given.read ?? []), ...(given.unopened ?? [])]);
      // Nor is what no list names known to be theirs to read.
      if (!given.complete || (given.readCut === true && !given.allNamed))
        this.live.leaveUnnamed();
    }
    this.journals = new RunJournals((runId, after) =>
      running.readJournal({ orgId, runId }, after),
    );
    this.journals.follow(root.runId);
  }

  /** Reads on in the journals; whether they name something new. */
  async read(): Promise<boolean> {
    let isNew = false;
    await this.journals.next((event, runId) => {
      if (this.live.watch(this.readIn(event, runId))) isNew = true;
      if (this.forOthers) return;
      for (const id of readAsAgentBy(event, runId)) this.agentRead.add(id);
      for (const file of broughtInRun(event)) {
        const id = (file as { recordId?: unknown } | null)?.recordId;
        if (typeof id === 'string') this.broughtNow.add(id);
      }
    });
    return (await this.watchBrought()) || isNew;
  }

  /** `read` for a view that stays open: while something can't be read what comes waits, as while no check answers. */
  async readOn(): Promise<boolean> {
    const isNew = await this.read();
    if (this.isUnread)
      this.live.unread(async () => {
        if (await this.read()) this.live.brought(false);
        if (this.isUnread) throw new Error('A journal can not be read');
      });
    return isNew;
  }

  /** Counts what a service agent read that the asker brought themselves. */
  private async watchBrought(): Promise<boolean> {
    if (this.agentRead.size === 0) return false;
    const { orgId, sessionId } = this.root;
    const brought = await this.journals.reading('brought', async () => {
      const said = await this.running.brought?.()?.({
        orgId,
        userId: this.userId,
        sessionId,
      });
      if (said === undefined)
        throw new Error('Nothing can say what the asker brought');
      return said;
    });
    return this.live.watch(
      [...this.agentRead].filter(
        (id) => this.broughtNow.has(id) || brought?.has(id) === true,
      ),
    );
  }

  /** Not all it rests on is known now. */
  private get isUnread(): boolean {
    return this.journals.isUnread;
  }

  private readIn(event: JournalEvent, runId: string): string[] {
    if (!this.forOthers) return readByActor(event, runId);
    const { recordIds, named } = readForOthers(event, runId);
    if (!named) this.live.leaveUnnamed();
    return recordIds;
  }

  /**
   * Asks about all of it now: hidden unless every journal was read and the check says that all of it is open, as a
   * finished run is.
   */
  async hidden(): Promise<boolean> {
    if (this.isUnread) this.live.doubt();
    else await this.live.confirm([], VIEW_WAIT_MS);
    return this.live.lost || this.live.held;
  }

  /** Whether it is hidden by what `said` was told of its sources, or because those are not all known. */
  hiddenBy(said: LiveSources): boolean {
    return (
      this.isUnread ||
      this.live.unnamed ||
      citing(this.live.all()).some((item) => said.hides(item))
    );
  }
}

/**
 * Whether a finished run still shows its actor what it did: a run's views (its stream, timeline, activity, follow-ups
 * and its jobs) show no more than the chat shows of the answer it wrote. A child follows its root run's answer. While
 * the root run is going there is no answer to judge: its views, lists and files go by what it rests on (`running`).
 */
export class OwnRunViews {
  constructor(
    private readonly runs: RunReader,
    /** Looked up at each read, as the conversation module binds it later; none bound: nothing is hidden. */
    private readonly check: () => OwnAnswerCheck | undefined,
    /** Absent: a run still going hides nothing. */
    private readonly running?: RunningRuns,
  ) {}

  /**
   * Whether `run` is hidden from its actor now. Of a run still going this holds for this read alone: what is open again
   * is shown again, and its end is judged by the chat's answer. What could not be checked now counts as hidden; `sure`:
   * it throws instead.
   */
  async hidden(run: RunRef, sure = false): Promise<boolean> {
    return (await this.hiddenAmong([run], undefined, sure)).has(run.runId);
  }

  /** What `run` rests on while its root run is going; null once that ended, or when nothing can say it. */
  async runningSources(run: RunRef): Promise<RunningSources | null> {
    const check = this.running?.check();
    if (this.running === undefined || check === undefined) return null;
    const root = await this.requestOf(run);
    return root === null || TERMINAL_RUN_STATUSES.has(root.status)
      ? null
      : new RunningSources(root, this.running, check);
  }

  /**
   * The runs of one org among `runs` whose answer their chat hides from `viewerId` (the first run's actor, by default),
   * or that go on and rest on a source not open to them; a run nothing can say it of is hidden.
   */
  async hiddenAmong(
    runs: readonly RunRef[],
    viewerId?: string,
    sure = false,
  ): Promise<ReadonlySet<string>> {
    const { ended, shown, closed, unconfirmed } = await this.verdicts(
      runs,
      viewerId,
    );
    if (
      sure &&
      ended.some(
        ({ root }) => root !== null && unconfirmed?.has(root.runId) === true,
      )
    )
      throw new Error('Whether the chat shows the answer could not be checked');
    return new Set([
      ...closed,
      ...ended
        .filter(({ root }) => root === null || !shown.has(root.runId))
        .map(({ run }) => run.runId),
    ]);
  }

  /**
   * Those of `runIds` whose files are kept from the session's owner: the ones whose answer the chat hides from them, or
   * that go on and rest on a source not open to them.
   * A run with no answer in the chat any more (its turn was regenerated) can't be judged by one: its files are kept
   * back too, but only once another answer is hidden, so that who lost nothing keeps every file.
   */
  async filesHidden(
    orgId: string,
    runIds: readonly string[],
    viewerId: string,
  ): Promise<ReadonlySet<string>> {
    if (this.check() === undefined) return new Set();
    const found = await Promise.all(
      runIds.map(async (runId) => ({
        runId,
        run: await this.runs.get(orgId, runId),
      })),
    );
    const { ended, shown, absent, closed } = await this.verdicts(
      found.flatMap(({ run }) => run ?? []),
      viewerId,
    );
    const withheld = new Set(closed);
    const unjudged = found.flatMap(({ runId, run }) =>
      run === null ? [runId] : [],
    );
    for (const { run, root } of ended) {
      if (root === null || absent.has(root.runId)) unjudged.push(run.runId);
      else if (!shown.has(root.runId)) withheld.add(run.runId);
    }
    return withheld.size === 0 ? withheld : new Set([...withheld, ...unjudged]);
  }

  /**
   * The ended runs among `runs` with their root, and what the chat does with each root's answer; and those that go on
   * and rest on a source not open to the viewer (`closed`).
   */
  private async verdicts(
    runs: readonly RunRef[],
    viewerId?: string,
  ): Promise<
    OwnAnswerVerdicts & {
      ended: Array<{ run: RunRef; root: RunRef | null }>;
      closed: ReadonlySet<string>;
    }
  > {
    const check = this.check();
    const first = runs[0];
    if (first === undefined)
      return { ...NOTHING_CONFIRMED, ended: [], closed: new Set() };
    const roots = await Promise.all(
      runs.map(async (run) => ({ run, root: await this.requestOf(run) })),
    );
    const ended = roots.filter(
      ({ root }) => root === null || TERMINAL_RUN_STATUSES.has(root.status),
    );
    const closed = await this.closedAmong(first.orgId, roots, viewerId);
    if (check === undefined) return { ...NOTHING_CONFIRMED, ended: [], closed };
    const answers = new Map(
      ended.flatMap(({ root }) =>
        root === null
          ? []
          : [
              [
                root.runId,
                {
                  sessionId: root.sessionId,
                  runId: root.runId,
                  ...(root.agentKey !== undefined &&
                    root.agentKey !== '' && { agentKey: root.agentKey }),
                },
              ] as const,
            ],
      ),
    );
    let verdicts = NOTHING_CONFIRMED;
    if (answers.size > 0) {
      try {
        verdicts = await check({
          orgId: first.orgId,
          userId: viewerId ?? first.actorId,
          answers: [...answers.values()],
        });
      } catch {
        // Nothing confirmed them: hidden, as the chat hides an answer it could not check.
        verdicts = {
          ...NOTHING_CONFIRMED,
          unconfirmed: new Set(answers.keys()),
        };
      }
    }
    return { ...verdicts, ended, closed };
  }

  /**
   * The runs among `runs` whose root run goes on and is hidden from `viewerId`: one check for all that they rest on,
   * so that a long list which can't be checked is one failure of it.
   */
  private async closedAmong(
    orgId: string,
    runs: ReadonlyArray<{ run: RunRef; root: RunRef | null }>,
    viewerId: string | undefined,
  ): Promise<ReadonlySet<string>> {
    const { running } = this;
    const check = running?.check();
    if (running === undefined || check === undefined) return new Set();
    const going = new Map<string, RunningSources>();
    for (const { root } of runs)
      if (
        root !== null &&
        !TERMINAL_RUN_STATUSES.has(root.status) &&
        !going.has(root.runId)
      )
        going.set(
          root.runId,
          new RunningSources(root, running, check, viewerId),
        );
    const all = [...going.values()];
    await Promise.all(all.map((sources) => sources.read()));
    const said = new Map<string, LiveSources>();
    await Promise.all(
      [...new Set(all.map(({ userId }) => userId))].map(async (userId) => {
        const theirs = all.filter((sources) => sources.userId === userId);
        const once = new LiveSources((recordIds) =>
          check({ orgId, userId, recordIds }),
        );
        said.set(userId, once);
        await once.confirm(
          citing(theirs.flatMap((sources) => sources.live.all())),
          VIEW_WAIT_MS,
        );
        once.close();
      }),
    );
    return new Set(
      runs.flatMap(({ run, root }) => {
        const sources = going.get(root?.runId ?? '');
        const once = said.get(sources?.userId ?? '');
        return sources !== undefined &&
          once !== undefined &&
          sources.hiddenBy(once)
          ? [run.runId]
          : [];
      }),
    );
  }

  /** The request `run` belongs to, the run a chat shows the answer of: itself for a root; null when a parent is gone. */
  async requestOf(run: RunRef): Promise<RunRef | null> {
    let current = run;
    // A store may hold `parent: null` on a root run (`childOf`).
    for (
      let parent = childOf(current), up = 0;
      parent !== null;
      parent = childOf(current), up += 1
    ) {
      const above: RunRef | null =
        up < MAX_PARENTS ? await this.runs.get(run.orgId, parent.runId) : null;
      if (above === null) return null;
      current = above;
    }
    return current;
  }
}

/** What a finalized answer keeps once its text and sources are gone: how it ended. */
const ANSWER_ENDING = [
  'outcome',
  'answerMatchType',
  'errorCode',
  // The chat words a removed source's answer differently from one its reader can't open.
  'sourceRemoved',
] as const;

/**
 * What a hidden run's views are made from: that it ran and how it ended. Every other event may hold what it read or
 * wrote (a result, a call's arguments, a command's output, a job's goal), so none is kept.
 */
export const hiddenRunEvents = (events: JournalEvent[]): JournalEvent[] =>
  events.flatMap((event) => {
    if (event.type === ANSWER_FINALIZED) {
      const ending = Object.fromEntries(
        ANSWER_ENDING.flatMap((key) =>
          event.data?.[key] === undefined ? [] : [[key, event.data[key]]],
        ),
      );
      return [
        {
          ...event,
          data: { ...ending, answer: '', partTexts: [], citations: [] },
        },
      ];
    }
    if (!event.type.startsWith('run.')) return [];
    if (event.data?.['message'] === undefined) return [event];
    // A failure's own words may quote what the run read; its error type words it.
    const { message: _message, ...data } = event.data;
    return [{ ...event, data }];
  });
