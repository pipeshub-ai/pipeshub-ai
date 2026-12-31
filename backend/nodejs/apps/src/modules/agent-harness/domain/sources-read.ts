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
import {
  LIVE_RECORD_ID_PREFIX,
  type CheckedSource,
} from '../projection/citation-source';
import type { JournalEvent } from './journal';
import { journalRecordIds } from './journal-record-redaction';
import { MEMORY_RECALLED_EVENT } from './memory';
import type { SourcesGiven } from './sources-given';
import {
  isUnnamedFailure,
  parseTurnLabel,
  type TurnLabel,
} from './turn-labels';

export interface SourcesRead {
  /** Record ids, sorted, each once; a live item's temporary id (`live:`) too, which no record check can decide. */
  recordIds: string[];
  /** False when the run read something these ids do not name. */
  complete: boolean;
  /**
   * These ids, with what the answers before it used (`SourcesGiven`), are all that reached the answer: the AI backend's
   * own account of the run, which knows what its code and its sub-agents were given. An answer can say nothing that did
   * not reach its run, so what holds for a file made of it holds for its own text and for a later answer given it: who
   * can open every one of them may read it. It is no word for an item among them that no check can decide (a live item),
   * and it is only for the lists of the row it is stored on.
   */
  allNamed?: true;
  /**
   * `complete` was said with the calls that name nothing counted (a connector's or an MCP server's tool, code). Without
   * it the answer's steps decide.
   */
  callsCounted?: true;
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
  /**
   * Those of `recordIds` that the run only counted ("it is in 1,000 records"): nothing in them was shown, so the answer
   * keeps its text once one of them is deleted (`readsDeleted`). Whoever may read the answer is judged by them as by the
   * rest.
   */
  counted?: string[];
  /**
   * Those of `recordIds` that the figures of a record query rest on, matched or left out, of which the run was shown
   * nothing else. Anyone else who reads the answer is judged by them as by the rest. The person who asked is not: they keep
   * a number they were told, and the answer keeps its text once one of them is deleted.
   */
  tallied?: string[];
  /**
   * Whether a memory reached the run or a sub-agent of it, also where the answer's label is incomplete and names none.
   * Absent on a list stored before lists said so: its label and its run's journal tell.
   */
  memories?: boolean;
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
/** Among `skillLabels`: the worker's list of all that reached the answer it is written with. It told the run nothing. */
const ANSWER_SOURCES = 'harness/answer_sources';
/** Among `skillLabels`: the records of its event that the call only counted (`SourcesRead.counted`). */
const COUNTED = 'harness/counted';
/**
 * Among `skillLabels`: the records the figures of its event rest on (`SourcesRead.tallied`). `knownRecordIds` leaves them
 * out, so what reads that list alone for the person who asked, or for a deletion, does not count them.
 */
const TALLIED = 'harness/tallied';
/** Among `skillLabels`: a memory the run looked up (`memory:<id>`). */
const LOOKED_UP_MEMORY = 'memory:';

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

/** An entry of `skillLabels` in which the worker itself says that not all it read is named. No skill has such a name. */
const saysUnnamed = (entry: unknown): boolean =>
  isObject(entry) &&
  typeof entry.skill === 'string' &&
  entry.skill.startsWith('harness/') &&
  isObject(entry.label) &&
  entry.label.unnamedReads === true;

const isMemory = (entry: unknown): boolean =>
  isObject(entry) &&
  (typeof entry.memoryId === 'string' ||
    (typeof entry.skill === 'string' &&
      entry.skill.startsWith(LOOKED_UP_MEMORY)));

/** Collects record ids; `add` says false once the item named nothing a record check can decide. */
class Collector {
  private readonly ids = new Set<string>();
  /** What earlier turns had read, whoever read it: it doesn't change whom this run read as. */
  private readonly told = new Set<string>();
  private readonly counted = new Set<string>();
  private readonly tallied = new Set<string>();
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

  /**
   * Text an earlier turn wrote, with that turn's label; `entries` are one journaled list of them. A memory that does
   * not say its label leaves no read out may rest on one nobody can name.
   */
  earlier(entries: unknown): void {
    if (!Array.isArray(entries)) {
      this.complete = false;
      return;
    }
    for (const entry of entries as unknown[]) {
      const label = isObject(entry) ? parseTurnLabel(entry.label) : null;
      if (label?.complete !== true || saysUnnamed(entry)) this.complete = false;
      if (isMemory(entry) && label?.unnamedReads !== false)
        this.complete = false;
      for (const source of label?.sources ?? []) {
        if (source.kind === 'live') this.complete = false;
        else this.told.add(source.recordId);
      }
    }
  }

  /** Records whose ids alone were used, for a count. */
  count(ids: Iterable<string>): void {
    for (const id of ids) {
      this.counted.add(id);
      if (!this.agentReads) this.asAgent = false;
    }
  }

  /** Records the figures of a query rest on. */
  tally(ids: Iterable<string>): void {
    for (const id of ids) {
      this.tallied.add(id);
      if (!this.agentReads) this.asAgent = false;
    }
  }

  unknown(): void {
    this.complete = false;
  }

  merge(other: SourcesRead | undefined): void {
    if (other === undefined) return;
    this.readBy(other.asAgent === true);
    const told = new Set(other.told ?? []);
    const counted = new Set(other.counted ?? []);
    const tallied = new Set(other.tallied ?? []);
    this.count(counted);
    this.tally(tallied);
    for (const id of other.recordIds) {
      if (told.has(id)) this.told.add(id);
      else if (!counted.has(id) && !tallied.has(id)) this.add(id);
    }
    if (!other.complete) this.complete = false;
  }

  result(): SourcesRead | undefined {
    const read = new Set([...this.ids, ...this.told, ...this.counted]);
    const all = new Set([...read, ...this.tallied]);
    if (all.size === 0 && this.complete) return undefined;
    const asAgent =
      this.asAgent && this.ids.size + this.counted.size + this.tallied.size > 0;
    const isCut = all.size > MAX_SOURCES_READ;
    // Nothing says of a list that was cut which of it was only tallied, so none of that is on it.
    const recordIds = [...(isCut ? read : all)]
      .sort()
      .slice(0, MAX_SOURCES_READ);
    const told = recordIds.filter(
      (id) => this.told.has(id) && !this.ids.has(id) && !this.counted.has(id),
    );
    const counted = recordIds.filter(
      (id) => this.counted.has(id) && !this.ids.has(id) && !this.told.has(id),
    );
    const tallied = recordIds.filter((id) => !read.has(id));
    return {
      recordIds,
      complete: this.complete && !isCut,
      ...(asAgent && { asAgent }),
      ...(told.length > 0 && { told }),
      ...(counted.length > 0 && { counted }),
      ...(tallied.length > 0 && { tallied }),
    };
  }
}

type RunEvent = Pick<JournalEvent, 'type' | 'runId' | 'data'>;

const listsAnswer = (entry: unknown): entry is Json =>
  isObject(entry) && entry.skill === ANSWER_SOURCES;
const listsCounted = (entry: unknown): entry is Json =>
  isObject(entry) && entry.skill === COUNTED;
const listsTallied = (entry: unknown): entry is Json =>
  isObject(entry) && entry.skill === TALLIED;

/** The records those of `labels` list that `lists` names. */
const listedIn = (
  labels: unknown,
  lists: (entry: unknown) => entry is Json,
): Set<string> =>
  new Set(
    (Array.isArray(labels) ? (labels as unknown[]) : [])
      .filter(lists)
      .flatMap((entry) => parseTurnLabel(entry.label)?.sources ?? [])
      .flatMap((source) => (source.kind === 'live' ? [] : [source.recordId])),
  );

/**
 * `read` with `allNamed` when the worker listed, right before the answer the run ended with, all that reached it, and
 * every record of that list is in `read` or in what the answer was `given`: a reader who can open those then has all of
 * it. An answer of another attempt, a later one, or a record that neither names, is no such word. Where the run named
 * nothing itself, the list is what says that it read nothing.
 */
export function withAllNamed(
  read: SourcesRead | undefined,
  given: SourcesGiven | undefined,
  events: ReadonlyArray<
    RunEvent & Pick<JournalEvent, 'seq' | 'attemptId' | 'writer'>
  >,
  runId: string,
): SourcesRead | undefined {
  if (given === undefined || read?.complete === false) return read;
  const own = events.filter((event) => event.runId === runId);
  const answer = own.filter((event) => event.type === ANSWER_FINALIZED).pop();
  const said = own.find(
    (event) =>
      answer !== undefined &&
      event.type === CITATIONS_EVENT &&
      event.seq === answer.seq - 1 &&
      event.attemptId === answer.attemptId,
  );
  const entries: unknown = said?.data?.skillLabels;
  const entry = Array.isArray(entries) ? entries.find(listsAnswer) : undefined;
  const label = parseTurnLabel(entry?.label);
  if (label?.complete !== true || label.unnamedReads !== false) return read;
  const named = new Set([
    ...(read?.recordIds ?? []),
    ...given.recordIds,
    ...(given.read ?? []),
  ]);
  return label.sources.every(
    (source) => source.kind !== 'live' && named.has(source.recordId),
  )
    ? { ...(read ?? { recordIds: [], complete: true }), allNamed: true }
    : read;
}

/**
 * `read` as the answer stores it, held against `label`, the run's own and its sub-agents': the list names records alone,
 * so where the label can't say what the run used, the list is not whole either, unless the worker listed all of it
 * (`withAllNamed`). A run that ended before it wrote an answer said nothing of its calls, and its steps decide.
 */
export const withCallsCounted = (
  read: SourcesRead | undefined,
  label: Pick<TurnLabel, 'complete'>,
  events: readonly RunEvent[],
  runId: string,
): SourcesRead | undefined =>
  read === undefined ||
  !events.some((e) => e.type === ANSWER_FINALIZED && e.runId === runId)
    ? read
    : {
        ...read,
        complete: read.complete && (label.complete || read.allNamed === true),
        callsCounted: true,
      };

/**
 * `label` as the answer stores it beside `read`: unknown where the run, or a sub-agent, read something that list says it
 * can't name.
 */
export const labelWithRead = (
  label: TurnLabel,
  read: SourcesRead | undefined,
): TurnLabel =>
  read === undefined || read.complete || !label.complete
    ? label
    : { ...label, complete: false, sources: [] };

/**
 * Whether these events, of any run, name something that reached a model: a record, a live item, something no id names,
 * a source of an earlier text or memory, or a file or record a message brought. Public web pages are none.
 */
export function namesARead(
  events: ReadonlyArray<Pick<JournalEvent, 'type' | 'data'>>,
): boolean {
  const asOne = events.map(({ type, data }) => ({ type, data, runId: '' }));
  if (sourcesReadOfRun(asOne, '') !== undefined) return true;
  return events.some(({ type, data }) => {
    if (type === 'input.queued')
      return [data?.['attachments'], data?.['recordIds']].some(
        (list) => Array.isArray(list) && list.length > 0,
      );
    if (type !== CITATIONS_EVENT) return false;
    const entries: unknown = data?.['skillLabels'];
    return (
      Array.isArray(entries) &&
      entries.some(
        (entry) =>
          listsAnswer(entry) &&
          parseTurnLabel(entry.label)?.sources.length !== 0,
      )
    );
  });
}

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
    if (isUnnamedFailure(event)) out.unknown();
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
    const labels: unknown = data.skillLabels;
    const counted = listedIn(labels, listsCounted);
    out.count(counted);
    out.tally(listedIn(labels, listsTallied));
    const known = data.knownRecordIds;
    if (Array.isArray(known))
      for (const id of known) if (!counted.has(id as string)) out.id(id);
    if (labels !== undefined)
      out.earlier(
        Array.isArray(labels)
          ? labels.filter(
              (entry) =>
                !listsAnswer(entry) &&
                !listsCounted(entry) &&
                !(
                  listsTallied(entry) &&
                  parseTurnLabel(entry.label)?.complete === true
                ),
            )
          : labels,
      );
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

/**
 * `read`, with whether a memory reached its run. One that can't say what it read keeps no list, as ever: a list, even an empty one,
 * says that a deleted record is not among what its tools returned. Its journal still tells of the memory.
 */
export const withMemories = (
  read: SourcesRead | undefined,
  reached = true,
): SourcesRead | undefined => read && { ...read, memories: reached };

/** A stored `counted` list; none when it is absent or malformed: every id then counts as read. */
export const countedIds = (value: unknown): string[] =>
  Array.isArray(value) &&
  value.every((id) => typeof id === 'string' && id !== '')
    ? (value as string[])
    : [];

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
  const counted = complete ? countedIds(value.counted) : [];
  const tallied = countedIds(value.tallied);
  return {
    recordIds: recordIds.slice(0, MAX_SOURCES_READ),
    complete,
    ...(complete && value.allNamed === true && { allNamed: true as const }),
    ...(value.callsCounted === true && { callsCounted: true as const }),
    ...(value.asAgent === true && { asAgent: true }),
    ...(told.length > 0 && { told }),
    ...(counted.length > 0 && { counted }),
    ...(tallied.length > 0 && { tallied }),
    ...(typeof value.memories === 'boolean' && { memories: value.memories }),
  };
}

/**
 * What of a list counts for the person who asked: all it names but what a query's figures rest on
 * (`SourcesRead.tallied`).
 */
export const readByAsker = (
  read: Pick<SourcesRead, 'recordIds' | 'tallied'> | undefined,
): string[] => {
  if (read === undefined) return [];
  const tallied = new Set(read.tallied ?? []);
  return tallied.size === 0
    ? read.recordIds
    : read.recordIds.filter((id) => !tallied.has(id));
};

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

/** `value` as another person's copy keeps it: who has it is not who was told the figures, so what they rest on counts. */
export function withTalliesCounted(value: unknown): unknown {
  if (!isObject(value) || !('tallied' in value)) return value;
  const { tallied, ...rest } = value;
  const counted = [...countedIds(rest.counted), ...countedIds(tallied)];
  return counted.length === 0 ? rest : { ...rest, counted: counted.sort() };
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
