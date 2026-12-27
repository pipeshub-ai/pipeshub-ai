import type { JournalEvent } from '../domain/journal';
import { ANSWER_FINALIZED } from '../domain/journal-record-redaction';
import {
  childOf,
  HarnessRun,
  TERMINAL_RUN_STATUSES,
} from '../domain/execution';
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
  'orgId' | 'runId' | 'sessionId' | 'actorId' | 'agentKey' | 'status' | 'parent'
>;

/**
 * Whether a finished run still shows its actor what it did: a run's views (its stream, timeline, activity, follow-ups
 * and its jobs) show no more than the chat shows of the answer it wrote. A child follows its root run's answer. While
 * the root run is going nothing is hidden: its tools just read their sources with the actor's own access.
 */
export class OwnRunViews {
  constructor(
    private readonly runs: RunReader,
    /** Looked up at each read, as the conversation module binds it later; none bound: nothing is hidden. */
    private readonly check: () => OwnAnswerCheck | undefined,
  ) {}

  async hidden(run: RunRef): Promise<boolean> {
    return (await this.hiddenAmong([run])).has(run.runId);
  }

  /**
   * The runs of one org among `runs` whose answer their chat hides from `viewerId` (the first run's actor, by default);
   * a run nothing can say it of is hidden.
   */
  async hiddenAmong(
    runs: readonly RunRef[],
    viewerId?: string,
  ): Promise<ReadonlySet<string>> {
    const { ended, shown } = await this.verdicts(runs, viewerId);
    return new Set(
      ended
        .filter(({ root }) => root === null || !shown.has(root.runId))
        .map(({ run }) => run.runId),
    );
  }

  /**
   * Those of `runIds` whose files are kept from the session's owner: the ones whose answer the chat hides from them.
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
    const { ended, shown, absent } = await this.verdicts(
      found.flatMap(({ run }) => run ?? []),
      viewerId,
    );
    const withheld = new Set<string>();
    const unjudged = found.flatMap(({ runId, run }) =>
      run === null ? [runId] : [],
    );
    for (const { run, root } of ended) {
      if (root === null || absent.has(root.runId)) unjudged.push(run.runId);
      else if (!shown.has(root.runId)) withheld.add(run.runId);
    }
    return withheld.size === 0 ? withheld : new Set([...withheld, ...unjudged]);
  }

  /** The ended runs among `runs` with their root, and what the chat does with each root's answer. */
  private async verdicts(
    runs: readonly RunRef[],
    viewerId?: string,
  ): Promise<
    OwnAnswerVerdicts & {
      ended: Array<{ run: RunRef; root: RunRef | null }>;
    }
  > {
    const check = this.check();
    const first = runs[0];
    if (check === undefined || first === undefined)
      return { ...NOTHING_CONFIRMED, ended: [] };
    const roots = await Promise.all(
      runs.map(async (run) => ({ run, root: await this.rootOf(run) })),
    );
    const ended = roots.filter(
      ({ root }) => root === null || TERMINAL_RUN_STATUSES.has(root.status),
    );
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
      }
    }
    return { ...verdicts, ended };
  }

  /** The run a chat shows the answer of; null when a parent is gone. */
  private async rootOf(run: RunRef): Promise<RunRef | null> {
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
