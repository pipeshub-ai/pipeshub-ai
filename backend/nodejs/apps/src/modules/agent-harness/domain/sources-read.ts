/**
 * What an answer's run read through its tools: the records its searches and fetches returned, cited or not. An
 * answer can state a fact its own search returned without citing it, so another person reads it only when every record
 * its run read is readable to them now (`redactMessagesFor`). Pure.
 *
 * The AI backend sends it with the answer of a turn on today's loop (`sourcesRead` in `complete`); a durable run's is
 * read here from its journal, the records each tool call added to the citation state (`x.pipeshub.citations.recorded`).
 * Public web results name no record and are left out. An item that names no record, a list past `MAX_SOURCES_READ`, or
 * a child run too deep to read leaves it incomplete: another person's answer is then unconfirmed for them.
 */
import type { JournalEvent } from './journal';

export interface SourcesRead {
  /** Record ids, sorted, each once; a live item's temporary id (`live:`) too, which no record check can decide. */
  recordIds: string[];
  /** False when the run read something these ids do not name. */
  complete: boolean;
  /**
   * These ids, with what the answers before it used (`SourcesGiven`), are all a file made of the answer can repeat:
   * the AI backend's own account of the run, which knows what its code was given. For files only: who may read the
   * answer is decided without it.
   */
  namesAll?: true;
}

/** Ids kept at most; past it the list is incomplete. */
export const MAX_SOURCES_READ = 2000;

const CITATIONS_EVENT = 'x.pipeshub.citations.recorded';
const ANSWER_FINALIZED = 'x.pipeshub.answer.finalized';

type Json = Record<string, unknown>;

const isObject = (value: unknown): value is Json =>
  value !== null && typeof value === 'object' && !Array.isArray(value);

const firstText = (item: Json, keys: readonly string[]): string | undefined => {
  for (const key of keys) {
    const value = item[key];
    if (typeof value === 'string' && value !== '') return value;
  }
  return undefined;
};

/** Collects record ids; `add` says false once the item named nothing a record check can decide. */
class Collector {
  private readonly ids = new Set<string>();
  private complete = true;

  /** A record, a block or a tool record, as the citation state holds it (snake or camel case, or under `metadata`). */
  item(value: unknown): void {
    // A record the search could not fetch is held as null: nothing of it reached the model.
    if (value === null || value === undefined) return;
    if (!isObject(value)) {
      this.complete = false;
      return;
    }
    const meta = isObject(value.metadata) ? value.metadata : value;
    // A public web result names no record anyone could lose.
    if (meta.sourceKind === 'web' || meta.origin === 'WEB_SEARCH') return;
    const id = firstText(meta, ['recordId', 'record_id', 'id', '_key']);
    if (id === undefined) this.complete = false;
    else this.ids.add(id);
  }

  id(value: unknown): void {
    if (typeof value === 'string' && value !== '') this.ids.add(value);
    else this.complete = false;
  }

  unknown(): void {
    this.complete = false;
  }

  merge(other: SourcesRead | undefined): void {
    if (other === undefined) return;
    for (const id of other.recordIds) this.ids.add(id);
    if (!other.complete) this.complete = false;
  }

  result(): SourcesRead | undefined {
    if (this.ids.size === 0 && this.complete) return undefined;
    const sorted = [...this.ids].sort();
    return sorted.length > MAX_SOURCES_READ
      ? { recordIds: sorted.slice(0, MAX_SOURCES_READ), complete: false }
      : { recordIds: sorted, complete: this.complete };
  }
}

type RunEvent = Pick<JournalEvent, 'type' | 'runId' | 'data'>;

/**
 * What `runId`'s own tool calls read, from its journal; `children` are its child runs' (`sourcesReadOfRun` each, or
 * null for a child that can't say what it read). Undefined when the run read no record.
 */
export function sourcesReadOfRun(
  events: readonly RunEvent[],
  runId: string,
  children: ReadonlyArray<SourcesRead | undefined | null> = [],
): SourcesRead | undefined {
  const out = new Collector();
  for (const event of events) {
    if (event.type !== CITATIONS_EVENT || event.runId !== runId) continue;
    const data = event.data;
    if (!isObject(data)) continue;
    if (isObject(data.records)) {
      for (const record of Object.values(data.records)) out.item(record);
    }
    for (const field of ['toolRecords', 'finalResults']) {
      const list = data[field];
      if (Array.isArray(list)) for (const item of list) out.item(item);
    }
    const known = data.knownRecordIds;
    if (Array.isArray(known)) for (const id of known) out.id(id);
  }
  for (const child of children) {
    // A child that could not be read read something nobody can name.
    if (child === null) out.unknown();
    else out.merge(child);
  }
  return out.result();
}

/**
 * What a run that named no record keeps (`sourcesReadOfRun` undefined): an empty list, or nothing when its journal
 * can't say so. A worker records a call's citation state only when there is some, so a call that recorded none read
 * nothing if the run's own label is complete, and is unknown if it is not: a call whose citations could not be prepared
 * leaves the same silence. What one call recorded says nothing of another.
 */
export function readNothingOf(
  events: readonly RunEvent[],
  runId: string,
): SourcesRead | undefined {
  const own = events.filter((event) => event.runId === runId);
  // Counted, not matched: an intent names its invocation, what a call recorded may name the model's id of the call.
  const count = (type: string, id: string): number =>
    new Set(
      own.flatMap((event) =>
        event.type === type && typeof event.data?.[id] === 'string'
          ? [event.data[id]]
          : [],
      ),
    ).size;
  const known =
    count(CITATIONS_EVENT, 'callId') >= count('tool.intent', 'invocationId') ||
    own.some(
      (event) =>
        event.type === ANSWER_FINALIZED &&
        (event.data?.['label'] as { complete?: unknown } | undefined)
          ?.complete === true,
    );
  return known ? { recordIds: [], complete: true } : undefined;
}

/** A stored or sent `sourcesRead`, checked; undefined when absent or malformed (the caller decides what that means). */
export function parseSourcesRead(value: unknown): SourcesRead | undefined {
  if (!isObject(value) || !Array.isArray(value.recordIds)) return undefined;
  const recordIds = value.recordIds.filter(
    (id): id is string => typeof id === 'string' && id !== '',
  );
  const complete =
    value.complete === true &&
    recordIds.length === value.recordIds.length &&
    recordIds.length <= MAX_SOURCES_READ;
  return {
    recordIds: recordIds.slice(0, MAX_SOURCES_READ),
    complete,
    ...(complete && value.namesAll === true && { namesAll: true as const }),
  };
}
