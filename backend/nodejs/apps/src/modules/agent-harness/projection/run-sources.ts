import type { JournalEvent } from '../domain/journal';
import { MEMORY_RECALLED_EVENT } from '../domain/memory';
import { readByAsker, sourcesReadOfRun } from '../domain/sources-read';
import { LIVE_RECORD_ID_PREFIX } from './citation-source';
import { spawnedChildren } from '../domain/turn-labels';

const CITATIONS_EVENT = 'x.pipeshub.citations.recorded';

/**
 * The records an event says the run read as its actor, or was told of by a memory of theirs (each checked for them before
 * the run gets it). What a service agent read as itself is not theirs to have lost, nor what a skill was written from.
 */
export const readByActor = (event: JournalEvent, runId: string): string[] => {
  if (event.type !== CITATIONS_EVENT && event.type !== MEMORY_RECALLED_EVENT)
    return [];
  const { skillLabels: _labels, ...data } = event.data ?? {};
  const read = sourcesReadOfRun([{ ...event, data }], runId);
  return read === undefined || read.asAgent === true ? [] : read.recordIds;
};

/** The records an event says the run read as a service agent: the asker's to lose only where they brought them. */
export const readAsAgentBy = (event: JournalEvent, runId: string): string[] => {
  if (event.type !== CITATIONS_EVENT) return [];
  const read = sourcesReadOfRun([event], runId);
  return read?.asAgent === true ? readByAsker(read) : [];
};

/**
 * What an event says the run read, whoever it read as and what its skills were written from, as someone other than its
 * asker is judged by; `named` is false when that leaves something out: a list cut short, a chat message or a live item.
 */
export const readForOthers = (
  event: JournalEvent,
  runId: string,
): { recordIds: string[]; named: boolean } => {
  const read = sourcesReadOfRun([event], runId);
  const recordIds = read?.recordIds ?? [];
  return {
    recordIds,
    named:
      read?.complete !== false &&
      !recordIds.some((id) => id.startsWith(LIVE_RECORD_ID_PREFIX)),
  };
};

/** The files and records an event says the asker brought while the run worked. */
export const broughtInRun = (event: JournalEvent): unknown[] => {
  if (event.type !== 'input.queued') return [];
  const { attachments, recordIds } = event.data ?? {};
  return [
    ...(Array.isArray(attachments) ? (attachments as unknown[]) : []),
    ...(Array.isArray(recordIds)
      ? recordIds.map((recordId: unknown) => ({ recordId }))
      : []),
  ];
};

/** The journals of runs and of the children they spawn, each read on from where it was left. */
export class RunJournals {
  private readonly after = new Map<string, number>();
  private begun = 0;
  /** What could not be read, each with the newest read that failed. */
  private readonly failed = new Map<string, number>();

  constructor(
    private readonly read: (
      runId: string,
      after: number,
    ) => Promise<JournalEvent[]>,
    /** A journal could not be read: it says nothing this time, and is read again the next. */
    private readonly unread: (error: unknown) => void = () => undefined,
  ) {}

  /** Something could not be read and was not since: what it names is not known. */
  get isUnread(): boolean {
    return this.failed.size > 0;
  }

  follow(runId: string): void {
    if (!this.after.has(runId)) this.after.set(runId, 0);
  }

  /** The children `runId` spawned in `events`. */
  spawnedBy(events: readonly JournalEvent[], runId: string): void {
    for (const child of spawnedChildren(events, runId)) this.follow(child);
  }

  /**
   * One read of `what`, or undefined when it fails. Reads can overlap: only one that began after the read that failed
   * says what that one could not.
   */
  async reading<T>(
    what: string,
    read: () => Promise<T>,
  ): Promise<T | undefined> {
    const turn = (this.begun += 1);
    try {
      const found = await read();
      if ((this.failed.get(what) ?? 0) < turn) this.failed.delete(what);
      return found;
    } catch (error) {
      this.failed.set(what, Math.max(turn, this.failed.get(what) ?? 0));
      this.unread(error);
      return undefined;
    }
  }

  /** What each run journalled since the last time, a child found on the way in the same pass. */
  async next(
    each: (event: JournalEvent, runId: string) => void,
  ): Promise<void> {
    for (const [runId, after] of this.after)
      await this.reading(runId, async () => {
        const events = await this.read(runId, after);
        this.spawnedBy(events, runId);
        for (const event of events)
          if (event.runId === runId) each(event, runId);
        this.after.set(runId, events.at(-1)?.seq ?? after);
      });
  }
}
