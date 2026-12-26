/**
 * What an answer's run read through its tools: the records its searches and fetches returned, cited or not. An
 * answer can state a fact its own search returned without citing it, so another person reads it only when every record
 * its run read is readable to them now (`redactMessagesFor`). Pure.
 *
 * The AI backend sends it with the answer of a turn on today's loop (`sourcesRead` in `complete`); a durable run's is
 * read here from its journal, the records each tool call added to the citation state (`x.pipeshub.citations.recorded`).
 * Public web results name no record and are left out. A chat message, an item that names no record, a list past
 * `MAX_SOURCES_READ`, or a child run too deep to read leaves it incomplete: another person's answer is then unconfirmed
 * for them.
 */
import { isChatCitation } from '../../../libs/repositories/conversation/citation-fields';
import { LIVE_RECORD_ID_PREFIX } from '../projection/citation-source';
import type { JournalEvent } from './journal';

export interface SourcesRead {
  /** Record ids, sorted, each once; a live item's temporary id (`live:`) too, which no record check can decide. */
  recordIds: string[];
  /** False when the run read something these ids do not name. */
  complete: boolean;
  /**
   * The run read all of them as a service agent's own identity, not as the asker: the agent's users read what it
   * found, so the asker's own answer is judged without them (`readAsAgent`). Another person's is judged by them all.
   */
  asAgent?: boolean;
  /** The knowledge limit of the token that asked: the run could reach nothing outside it (`madeWithin`). */
  within?: KnowledgeScope;
}

/** What a token limited to some sources may reach. */
export interface KnowledgeScope {
  apps: string[];
  recordGroups: string[];
  records: string[];
}

/** Ids kept at most; past it the list is incomplete. */
export const MAX_SOURCES_READ = 2000;

const CITATIONS_EVENT = 'x.pipeshub.citations.recorded';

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
  /** Whether every id so far was read as the agent, and whether the next ones are. */
  private asAgent = true;
  private agentReads = false;

  /** Whether what follows was read as a service agent. */
  readBy(agent: boolean): void {
    this.agentReads = agent;
  }

  private add(id: string): void {
    this.ids.add(id);
    if (!this.agentReads) this.asAgent = false;
  }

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
    // A chat message is private to its conversation, which no record check decides: listed, the deletion sweep would
    // read its id as a deleted record; left out silently, a reader who may not open that chat would pass the check.
    if (isChatCitation(meta)) {
      this.complete = false;
      return;
    }
    const id = firstText(meta, ['recordId', 'record_id', 'id', '_key']);
    if (id === undefined) this.complete = false;
    else this.add(id);
  }

  id(value: unknown): void {
    if (typeof value === 'string' && value !== '') this.add(value);
    else this.complete = false;
  }

  unknown(): void {
    this.complete = false;
  }

  merge(other: SourcesRead | undefined): void {
    if (other === undefined) return;
    this.readBy(other.asAgent === true);
    for (const id of other.recordIds) this.add(id);
    if (!other.complete) this.complete = false;
  }

  result(): SourcesRead | undefined {
    if (this.ids.size === 0 && this.complete) return undefined;
    const sorted = [...this.ids].sort();
    const asAgent = this.asAgent && sorted.length > 0;
    return {
      recordIds: sorted.slice(0, MAX_SOURCES_READ),
      complete: this.complete && sorted.length <= MAX_SOURCES_READ,
      ...(asAgent && { asAgent }),
    };
  }
}

type RunEvent = Pick<JournalEvent, 'type' | 'runId' | 'data'>;

/**
 * What `runId`'s own tool calls read, from its journal; `children` are its child runs' (`sourcesReadOfRun` each, or
 * undefined for a child that could not be read). Undefined when the run read no record.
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
    out.readBy(data.asAgent === true);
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

const sameIds = (a: unknown, b: readonly string[]): boolean =>
  Array.isArray(a) &&
  JSON.stringify([...(a as unknown[])].sort()) ===
    JSON.stringify([...b].sort());

/** Whether the answer that stores `sourcesRead` was asked for with a token limited to exactly `limit`. */
export function madeWithin(value: unknown, limit: KnowledgeScope): boolean {
  if (!isObject(value) || !isObject(value.within)) return false;
  const { apps, recordGroups, records } = value.within;
  return (
    sameIds(apps, limit.apps) &&
    sameIds(recordGroups, limit.recordGroups) &&
    sameIds(records, limit.records)
  );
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
    ...(value.asAgent === true && { asAgent: true }),
  };
}

/** What a stored `sourcesRead` says its run read as a service agent (`SourcesRead.asAgent`); undefined when none. */
export function readAsAgent(value: unknown): ReadonlySet<string> | undefined {
  const read = parseSourcesRead(value);
  return read?.asAgent === true ? new Set(read.recordIds) : undefined;
}

/** `value` as another person's copy keeps it: their run read as the agent for them, not for the copy's owner. */
export function withoutReadAsAgent(value: unknown): unknown {
  if (!isObject(value) || !('asAgent' in value)) return value;
  const { asAgent: _asAgent, ...rest } = value;
  return rest;
}

/**
 * The files the replies before an answer's last one may repeat, given the messages its run took, in order: those of every
 * message but the last, which only the last reply came after. The run's own list need not name a file it was handed.
 * Undefined when one has no id to check.
 */
export function filesBehindEarlier(
  taken: ReadonlyArray<{ attachments?: unknown }>,
): string[] | undefined {
  const ids = taken
    .slice(0, -1)
    .flatMap(({ attachments }) =>
      Array.isArray(attachments)
        ? attachments.map((file: unknown) =>
            isObject(file) ? file.recordId : undefined,
          )
        : [],
    );
  return ids.every((id): id is string => typeof id === 'string' && id !== '')
    ? [...new Set(ids)]
    : undefined;
}

/**
 * The records a run read, when its stored list says that it is all of them, the calls that name nothing counted;
 * undefined for any other list, and for none. A live item is in no list that a reader can be checked against.
 * Nor is a memory: what a run knew from one is in no record, so its list is not all of it.
 */
export function allItRead(value: unknown): string[] | undefined {
  if (
    !isObject(value) ||
    value.complete !== true ||
    value.callsCounted !== true ||
    value.memories === true ||
    !Array.isArray(value.recordIds)
  )
    return undefined;
  const ids = value.recordIds as unknown[];
  return ids.length <= MAX_SOURCES_READ &&
    ids.every(
      (id): id is string =>
        typeof id === 'string' &&
        id !== '' &&
        !id.startsWith(LIVE_RECORD_ID_PREFIX),
    )
    ? ids
    : undefined;
}
