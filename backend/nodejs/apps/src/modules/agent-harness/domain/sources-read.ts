/**
 * What an answer's run read through its tools: the records its searches and fetches returned, cited or not. An
 * answer can state a fact its own search returned without citing it, so another person reads it only when every record
 * its run read is readable to them now (`redactMessagesFor`). Pure.
 *
 * The AI backend sends it with the answer of a turn on today's loop (`sourcesRead` in `complete`); a durable run's is
 * read here from its journal, the records each tool call added to the citation state (`x.pipeshub.citations.recorded`).
 * What it was told of earlier work counts too: a memory it was given or looked up, and text an earlier run wrote for the
 * agent, each with the sources of the turn it was written in (`x.pipeshub.memory.recalled`, `skillLabels`).
 * Public web results name no record and are left out. A chat message, an item that names no record, a list past
 * `MAX_SOURCES_READ`, or a child run too deep to read leaves it incomplete: another person's answer is then unconfirmed
 * for them.
 */
import { isChatCitation } from '../../../libs/repositories/conversation/citation-fields';
import type { CheckedSource } from '../projection/citation-source';
import type { JournalEvent } from './journal';
import { journalRecordIds } from './journal-record-redaction';
import { MEMORY_RECALLED_EVENT } from './memory';
import { parseTurnLabel } from './turn-labels';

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
  /**
   * Those of `recordIds` that the run itself never read: an earlier turn had, which a memory or a skill it was given was
   * learned in. They say nothing of whom the run read as, so `asAgent` is not said of them (`readAsAgent`).
   */
  told?: string[];
  /** A memory reached the run or a sub-agent of it, also where the answer's label is incomplete and names none. */
  memories?: true;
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
const ANSWER_FINALIZED = 'x.pipeshub.answer.finalized';
const RECORD_ID_KEYS = ['recordId', 'record_id', 'id', '_key'] as const;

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
  /** What earlier turns had read, whoever read it: it doesn't change whom this run read as. */
  private readonly told = new Set<string>();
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
    const id = firstText(meta, RECORD_ID_KEYS);
    if (id === undefined) this.complete = false;
    else this.add(id);
  }

  id(value: unknown): void {
    if (typeof value === 'string' && value !== '') this.add(value);
    else this.complete = false;
  }

  /** Text an earlier turn wrote, with that turn's label; `entries` are one journaled list of them. */
  earlier(entries: unknown): void {
    if (!Array.isArray(entries)) {
      this.complete = false;
      return;
    }
    for (const entry of entries as unknown[]) {
      const label = isObject(entry) ? parseTurnLabel(entry.label) : null;
      if (label?.complete !== true) this.complete = false;
      for (const source of label?.sources ?? []) {
        if (source.kind === 'live') this.complete = false;
        else this.told.add(source.recordId);
      }
    }
  }

  unknown(): void {
    this.complete = false;
  }

  merge(other: SourcesRead | undefined): void {
    if (other === undefined) return;
    this.readBy(other.asAgent === true);
    const told = new Set(other.told ?? []);
    for (const id of other.recordIds) {
      if (told.has(id)) this.told.add(id);
      else this.add(id);
    }
    if (!other.complete) this.complete = false;
  }

  result(): SourcesRead | undefined {
    const sorted = [...new Set([...this.ids, ...this.told])].sort();
    if (sorted.length === 0 && this.complete) return undefined;
    const asAgent = this.asAgent && this.ids.size > 0;
    const recordIds = sorted.slice(0, MAX_SOURCES_READ);
    const told = recordIds.filter((id) => !this.ids.has(id));
    return {
      recordIds,
      complete: this.complete && sorted.length <= MAX_SOURCES_READ,
      ...(asAgent && { asAgent }),
      ...(told.length > 0 && { told }),
    };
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
    if (event.runId !== runId) continue;
    const data = event.data;
    if (event.type === MEMORY_RECALLED_EVENT) out.earlier(data?.['entries']);
    if (event.type !== CITATIONS_EVENT) continue;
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
    if (data.skillLabels !== undefined) out.earlier(data.skillLabels);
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

/** A record as the record authorization decides it: by its own access, or through a publication. */
export type RecordSource = Exclude<CheckedSource, { kind: 'live' }>;

/**
 * The records whose text `runId`'s own tool calls gave it and that it read as the person it acts for, so that person
 * could open each of them then: what they may have lost since. One read through a publication is named with it too.
 * Not here: what a service agent read as itself (`SourcesRead.asAgent`), a live item (read with a sign-in at its
 * source, which no indexed copy decides), and the folders and apps a listing only named. A record may be named twice.
 */
export function recordsReadAsPerson(
  events: readonly RunEvent[],
  runId: string,
): RecordSource[] {
  const read: RecordSource[] = [];
  for (const { type, runId: reader, data } of events) {
    if (type !== CITATIONS_EVENT || reader !== runId || !isObject(data))
      continue;
    if (data.asAgent === true) continue;
    for (const recordId of journalRecordIds(type, data))
      read.push({ kind: 'indexed', recordId });
    for (const entries of [data.records, data.finalResults, data.toolRecords]) {
      if (entries === null || typeof entries !== 'object') continue;
      for (const entry of Object.values(entries) as unknown[]) {
        if (!isObject(entry)) continue;
        const meta = isObject(entry.metadata) ? entry.metadata : entry;
        const recordId = firstText(meta, RECORD_ID_KEYS);
        const publicationId = firstText(meta, ['publicationId']);
        if (recordId !== undefined && publicationId !== undefined)
          read.push({ kind: 'indexed', recordId, publicationId });
      }
    }
  }
  return read;
}

/** Whether the run read as a service agent itself (`SourcesRead.asAgent`); undefined when it read nothing. */
export function readsAsAgent(
  events: readonly RunEvent[],
  runId: string,
): boolean | undefined {
  const read = events.find(
    (event) => event.type === CITATIONS_EVENT && event.runId === runId,
  );
  return read === undefined ? undefined : read.data?.['asAgent'] === true;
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
  const told = Array.isArray(value.told)
    ? value.told.filter((id): id is string => typeof id === 'string')
    : [];
  return {
    recordIds: recordIds.slice(0, MAX_SOURCES_READ),
    complete,
    ...(value.asAgent === true && { asAgent: true }),
    ...(told.length > 0 && { told }),
    ...(value.memories === true && { memories: true as const }),
  };
}

/** What a stored `sourcesRead` says its run read as a service agent (`SourcesRead.asAgent`); undefined when none. */
export function readAsAgent(value: unknown): ReadonlySet<string> | undefined {
  const read = parseSourcesRead(value);
  if (read?.asAgent !== true) return undefined;
  const told = new Set(read.told ?? []);
  return new Set(read.recordIds.filter((id) => !told.has(id)));
}

/** `value` as another person's copy keeps it: their run read as the agent for them, not for the copy's owner. */
export function withoutReadAsAgent(value: unknown): unknown {
  if (!isObject(value) || !('asAgent' in value)) return value;
  const { asAgent: _asAgent, ...rest } = value;
  return rest;
}
