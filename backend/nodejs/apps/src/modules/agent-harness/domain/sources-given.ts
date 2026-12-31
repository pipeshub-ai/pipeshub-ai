import {
  allItRead,
  countedIds,
  parseSourcesRead,
  readAsAgent,
  readByAsker,
  withoutReadAsAgent,
  withTalliesCounted,
} from './sources-read';
import { parseTurnLabel } from './turn-labels';

/**
 * The sources of the earlier answers an answer's run was given as the chat's history (`sourcesGiven` on its row). An
 * answer may repeat, translate or sum up what an earlier one said without reading or citing anything itself, so it is
 * judged by these as well as by its own. Decided when the turn's history is built, from the turns its model gets, and
 * kept apart from what the run read (`SourcesRead`) and from its citations: no list of sources shows them. Pure.
 */
import type { HarnessRun } from './execution';

export interface SourcesGiven {
  /** Record ids those answers used, sorted, each once. */
  recordIds: string[];
  /** Addresses of cited pages that name no record id. */
  urls?: string[];
  /** What the questions of those turns named as filters, by id: a source picked and deleted since is no access lost. */
  picked?: string[];
  /**
   * Named as filters too, but not open to the asker when they asked: they gave the answer nothing, so its asker is
   * judged without them. Everyone else is judged as if they were `picked`.
   */
  unopened?: string[];
  /**
   * Record ids those runs read without using them in what they show, or read as a service agent's own identity: the
   * person who asked reads those answers without them, and so any answer given them. They count for everyone else.
   */
  read?: string[];
  /** Those of the ids here that every one of those runs only counted (`SourcesRead.counted`). */
  counted?: string[];
  /**
   * Those of `read` and `asAgents` that nothing but the figures of the asker's own earlier answers rest on
   * (`SourcesRead.tallied`): they count for everyone else.
   */
  tallied?: string[];
  /**
   * What those runs read as a service agent's own identity, by agent: `read` holds these ids too. The answer stays, for
   * its asker as for anyone, only while the agent can still open them.
   */
  asAgents?: AgentSources[];
  /**
   * Those of `read` the asker may never have been able to open: what a service agent read as itself, and the sources
   * of an answer a regeneration leaves. The asker could open every other id here when the turn started.
   */
  mayLack?: string[];
  /**
   * Not all those runs read is named (a connector action, code, a live item, an incomplete list, or too many ids to
   * keep): the answer is unconfirmed for everyone but its asker.
   */
  readCut?: true;
  /**
   * Beside `readCut`: these name all that reached those answers all the same. The AI backend knows what code was given,
   * which an answer's steps don't say (`SourcesRead.allNamed`). Said only when it holds for every one of them.
   */
  allNamed?: true;
  /**
   * Beside `readCut`, when it is there only for answers from before these lists were kept, each given as its text alone:
   * another reader of the chat then sees this answer by what is named here, while the chat shows them every answer
   * before it. It says nothing for a file made of them, for results given again, or for a copy.
   */
  olderText?: true;
  /**
   * Set beside `complete: false` when that is only because there were too many to keep. Its asker is then judged by the
   * earlier answers of their chat too, as an answer from before these were kept is: the answer goes once one of those
   * does.
   */
  tooMany?: true;
  /**
   * A memory reached the run of one of those answers, or it can't say (`SourcesRead.memories`). False: none did, asked
   * as the list was made; absent, that is not known.
   */
  memories?: boolean;
  /** Beside `memories`: the labels of those answers name every one of them. */
  memoriesNamed?: true;
  /** False when the run was given a source these do not name: the answer is then unconfirmed for every reader. */
  complete: boolean;
}

/** What earlier answers used of what their runs read as one service agent. */
export interface AgentSources {
  agentKey: string;
  /** Record ids those answers show, or all their runs read where they show no source. */
  recordIds: string[];
  /** Record ids their runs read beside those. */
  read?: string[];
}

/** Whether a stored list names every source of the earlier answers its run was given, for a reader who did not ask. */
export const listsAllGiven = (value: unknown): boolean => {
  const given = parseSourcesGiven(value);
  return (
    given?.complete === true &&
    given.tooMany !== true &&
    (given.readCut !== true || given.allNamed === true)
  );
};

/**
 * Whether a run was handed sources before it read anything itself: a file or a record its question names, or what the
 * earlier answers it was given used. A source picked as a filter only narrows a search, so it is none.
 * A run without its question can't say.
 */
export function broughtSources(
  run: Pick<HarnessRun, 'input' | 'sourcesGiven'>,
): boolean {
  const { input, sourcesGiven: given } = run;
  if (!input) return true;
  const lists: ReadonlyArray<readonly unknown[] | undefined> = [
    input.attachments,
    input.recordIds,
    input.inputArtifacts,
    given?.recordIds,
    given?.urls,
    given?.read,
  ];
  return (
    lists.some((list) => list !== undefined && list.length > 0) ||
    given?.complete === false ||
    given?.readCut === true
  );
}

/** Ids and addresses an answer keeps at most; past it only the first ids are (`tooMany`), and it is unconfirmed for others. */
export const MAX_SOURCES_GIVEN = 2000;
/** Ids kept at most of what counts for everyone but the asker (`read`). */
export const MAX_READ_GIVEN = 1000;

const texts = (value: unknown): string[] | undefined =>
  Array.isArray(value) &&
  value.every((item) => typeof item === 'string' && item !== '')
    ? (value as string[])
    : undefined;

const sorted = (values: Iterable<string>): string[] =>
  [...new Set(values)].sort();

const joinAgentSources = (parts: readonly AgentSources[]): AgentSources[] =>
  sorted(parts.map((part) => part.agentKey)).map((agentKey) => {
    const mine = parts.filter((part) => part.agentKey === agentKey);
    const recordIds = sorted(mine.flatMap((part) => part.recordIds));
    const named = new Set(recordIds);
    const read = sorted(
      mine.flatMap((part) => part.read ?? []).filter((id) => !named.has(id)),
    );
    return { agentKey, recordIds, ...(read.length > 0 && { read }) };
  });

const parseAgentSources = (value: unknown): AgentSources[] | undefined => {
  if (!Array.isArray(value)) return undefined;
  const out: AgentSources[] = [];
  for (const item of value as unknown[]) {
    const entry = (item ?? {}) as Record<string, unknown>;
    const recordIds = texts(entry.recordIds);
    const read = texts(entry.read ?? []);
    if (
      typeof entry.agentKey !== 'string' ||
      entry.agentKey === '' ||
      recordIds === undefined ||
      read === undefined
    )
      return undefined;
    out.push({
      agentKey: entry.agentKey,
      recordIds,
      ...(read.length > 0 && { read }),
    });
  }
  return out;
};

/** Every record id `part` names, for whomever it counts. */
const idsNamed = (part: SourcesGiven): string[] => [
  ...part.recordIds,
  ...(part.picked ?? []),
  ...(part.unopened ?? []),
  ...(part.read ?? []),
  ...(part.asAgents ?? []).flatMap((agent) => [
    ...agent.recordIds,
    ...(agent.read ?? []),
  ]),
];

/** The ids of `part` its answers say something of, beyond how many there are. */
const idsTold = (part: SourcesGiven): string[] => {
  const counted = new Set([...(part.counted ?? []), ...(part.tallied ?? [])]);
  return idsNamed(part).filter((id) => !counted.has(id));
};

/** The ids of `part` that count for the person who asked as well. */
const idsBeyondTallies = (part: SourcesGiven): string[] => {
  const tallied = new Set(part.tallied ?? []);
  return idsNamed(part).filter((id) => !tallied.has(id));
};

/** Whether a file made of what `part` stands for names all it can repeat. */
const namesAllGiven = (part: SourcesGiven): boolean =>
  (part.complete && part.readCut !== true) || part.allNamed === true;

/** What `parts` together say of memories: one that came by any of them, named only where each that says so names its own. */
const memoriesOf = (
  parts: readonly SourcesGiven[],
): Pick<SourcesGiven, 'memories' | 'memoriesNamed'> => {
  const some = parts.filter((part) => part.memories === true);
  if (some.length === 0)
    return parts.some((part) => part.memories === false)
      ? { memories: false }
      : {};
  return {
    memories: true,
    ...(some.every((part) => part.memoriesNamed === true) && {
      memoriesNamed: true as const,
    }),
  };
};

/**
 * The sources of every one of `parts`; incomplete when one of them is, or when there are too many to keep. What is
 * known stays named even then: a file made of them closes with it.
 */
export function joinSourcesGiven(
  parts: Iterable<SourcesGiven | undefined>,
): SourcesGiven {
  const all = [...parts].filter(
    (part): part is SourcesGiven => part !== undefined,
  );
  const recordIds = sorted(all.flatMap((part) => part.recordIds));
  const urls = sorted(all.flatMap((part) => part.urls ?? []));
  const picked = sorted(all.flatMap((part) => part.picked ?? []));
  // One that was open to any of the turns is picked.
  const wasPicked = new Set(picked);
  const unopened = sorted(
    all
      .flatMap((part) => part.unopened ?? [])
      .filter((id) => !wasPicked.has(id)),
  );
  const asAgents = joinAgentSources(all.flatMap((part) => part.asAgents ?? []));
  const agentIds = asAgents.reduce(
    (n, part) => n + part.recordIds.length + (part.read ?? []).length,
    0,
  );
  // An agent's ids decide for the asker too: with too many of them, the chat's earlier answers do (`tooMany`).
  const over =
    recordIds.length +
      urls.length +
      picked.length +
      unopened.length +
      agentIds >
    MAX_SOURCES_GIVEN;
  const tooMany =
    (over || all.some((part) => part.tooMany === true)) &&
    all.every((part) => part.complete || part.tooMany === true);
  const used = new Set(recordIds);
  const read = sorted(
    all.flatMap((part) => part.read ?? []).filter((id) => !used.has(id)),
  );
  // One part's word that the asker could open an id is enough.
  const opened = new Set(
    all.flatMap((part) => {
      const lack = new Set(part.mayLack ?? []);
      return (part.read ?? []).filter((id) => !lack.has(id));
    }),
  );
  const told = new Set(all.flatMap(idsTold));
  const counted = sorted(
    all.flatMap((part) => part.counted ?? []).filter((id) => !told.has(id)),
  );
  const beyondTallies = new Set(all.flatMap(idsBeyondTallies));
  const onlyTallied = new Set(
    all
      .flatMap((part) => part.tallied ?? [])
      .filter((id) => !beyondTallies.has(id)),
  );
  const overRead = read.length > MAX_READ_GIVEN;
  // The ids the asker could open go first: those are the ones a file of theirs must name. What only a figure rests on
  // goes last.
  const rankOf = (id: string): number =>
    onlyTallied.has(id) ? 2 : opened.has(id) ? 0 : 1;
  const kept = overRead
    ? sorted(
        [...read]
          .sort((a, b) => rankOf(a) - rankOf(b))
          .slice(0, MAX_READ_GIVEN),
      )
    : read;
  const mayLack = kept.filter((id) => !opened.has(id));
  const cut = over || overRead || all.some((part) => part.readCut === true);
  const complete = !over && all.every((part) => part.complete);
  const allNamed = !over && !overRead && all.every(namesAllGiven);
  const named = new Set([
    ...kept,
    ...(over ? [] : asAgents).flatMap((part) => [
      ...part.recordIds,
      ...(part.read ?? []),
    ]),
  ]);
  const tallied = sorted([...onlyTallied].filter((id) => named.has(id)));
  const olderText =
    cut &&
    complete &&
    !overRead &&
    !allNamed &&
    all.every((part) => namesAllGiven(part) || part.olderText === true);
  return {
    recordIds: over ? recordIds.slice(0, MAX_SOURCES_GIVEN) : recordIds,
    ...(!over && urls.length > 0 && { urls }),
    ...(!over && picked.length > 0 && { picked }),
    ...(!over && unopened.length > 0 && { unopened }),
    ...(kept.length > 0 && { read: kept }),
    ...(!cut && complete && counted.length > 0 && { counted }),
    ...(tallied.length > 0 && { tallied }),
    // Past the limit an agent's ids go: the chat's earlier answers decide in their place.
    ...(!over && asAgents.length > 0 && { asAgents }),
    ...(mayLack.length > 0 && { mayLack }),
    ...(cut && { readCut: true as const }),
    ...(allNamed && (cut || !complete) && { allNamed: true as const }),
    ...(olderText && { olderText }),
    ...(tooMany && { tooMany }),
    ...memoriesOf(all),
    complete,
  };
}

/**
 * What a run is told of its history, for the files it makes: a file can repeat an earlier answer as an answer can, and
 * opens with these records. Whoever reads the file, what those runs read counts, used or not; the used ones go first,
 * so a file that can't keep them all keeps those. `mayLack` are those the file's owner may never have been able to open,
 * `tallied` those that never count for them. Never shown.
 */
export function sourcesGivenToRun(
  given: SourcesGiven,
): Pick<SourcesGiven, 'recordIds' | 'mayLack' | 'tallied' | 'complete'> {
  return {
    recordIds: [...new Set([...given.recordIds, ...(given.read ?? [])])],
    ...(given.mayLack !== undefined && { mayLack: given.mayLack }),
    ...(given.tallied !== undefined && { tallied: given.tallied }),
    complete: namesAllGiven(given),
  };
}

/**
 * `given` for a run whose question repeats words of others, whose sources nobody names. Its asker, who was shown those
 * words, reads the answer as before; to anyone else, and for a file it makes, what it was given is not known in full.
 */
export function withUnnamedWords(given: SourcesGiven): SourcesGiven {
  const joined = joinSourcesGiven([
    given,
    { recordIds: [], readCut: true, complete: true },
  ]);
  const { memories, ...rest } = joined;
  // Nor whether a memory came with them.
  return memories === false ? rest : joined;
}

/**
 * A copied answer after one the copy leaves out. `olderText` lets others read it while each answer before it is shown to
 * them, and nothing in the copy tells of that one any more, so for them what it was given is not known in full. Its asker
 * reads it as before.
 */
export function withoutOlderText<T extends { sourcesGiven?: unknown }>(
  answer: T,
): T {
  const given = parseSourcesGiven(answer.sourcesGiven);
  if (given?.olderText !== true) return answer;
  const { olderText: _olderText, ...rest } = given;
  return { ...answer, sourcesGiven: rest };
}

/**
 * A copied answer after a question whose words of others the copy leaves out: it may repeat them, and in the copy nothing
 * before it tells of them any more. One with no list gets one that says so, and that its asker is still judged by the
 * answers before it (`tooMany`).
 */
export function givenUnnamedWords<T extends { sourcesGiven?: unknown }>(
  answer: T,
): T {
  const given = parseSourcesGiven(answer.sourcesGiven) ?? {
    recordIds: [],
    tooMany: true as const,
    complete: false,
  };
  return { ...answer, sourcesGiven: withUnnamedWords(given) };
}

/**
 * The records of `given` its asker could open when the turn started, those the answers used first: a file of theirs closes
 * with them. Not what only a figure they were told rests on, which they keep.
 */
export function openedByAsker(given: SourcesGiven): string[] {
  const lack = new Set([...(given.mayLack ?? []), ...(given.tallied ?? [])]);
  return [
    ...given.recordIds,
    ...(given.read ?? []).filter((id) => !lack.has(id)),
  ];
}

/** A stored `sourcesGiven`; undefined when the row has none (written before it was recorded), incomplete when malformed. */
export function parseSourcesGiven(value: unknown): SourcesGiven | undefined {
  if (value === undefined || value === null) return undefined;
  const given = value as Record<string, unknown>;
  const recordIds = texts(given.recordIds);
  const urls = texts(given.urls ?? []);
  const picked = texts(given.picked ?? []);
  const unopened = texts(given.unopened ?? []);
  const read = texts(given.read ?? []);
  const asAgents = parseAgentSources(given.asAgents ?? []);
  const mayLack = texts(given.mayLack ?? []);
  const counted = countedIds(given.counted);
  const tallied = countedIds(given.tallied);
  if (
    recordIds === undefined ||
    urls === undefined ||
    picked === undefined ||
    unopened === undefined ||
    read === undefined ||
    asAgents === undefined ||
    mayLack === undefined
  )
    return { recordIds: [], readCut: true, memories: true, complete: false };
  return {
    recordIds,
    ...(urls.length > 0 && { urls }),
    ...(picked.length > 0 && { picked }),
    ...(unopened.length > 0 && { unopened }),
    ...(read.length > 0 && { read }),
    ...(counted.length > 0 && { counted }),
    ...(tallied.length > 0 && { tallied }),
    ...(asAgents.length > 0 && { asAgents }),
    ...(mayLack.length > 0 && { mayLack }),
    ...(given.readCut === true && { readCut: true as const }),
    ...(given.allNamed === true && { allNamed: true as const }),
    ...(given.olderText === true && { olderText: true as const }),
    ...(given.tooMany === true &&
      given.complete !== true && { tooMany: true as const }),
    ...(typeof given.memories === 'boolean' && { memories: given.memories }),
    ...(given.memories === true &&
      given.memoriesNamed === true && { memoriesNamed: true as const }),
    complete: given.complete === true,
  };
}

/**
 * The records an answer's label names and its lists don't: one from before the lists, or after such a one, says them
 * there alone. A list says more of a record it names (whether it was used, and whom it was read as), and a live item
 * leaves the lists of the answers after it cut (`readCut`).
 */
export const namedByLabelAlone = (row: object): string[] => {
  const { label, sourcesRead, sourcesGiven } = row as {
    label?: unknown;
    sourcesRead?: unknown;
    sourcesGiven?: unknown;
  };
  const given = parseSourcesGiven(sourcesGiven);
  const listed = new Set([
    ...(parseSourcesRead(sourcesRead)?.recordIds ?? []),
    ...(given?.recordIds ?? []),
    ...(given?.read ?? []),
  ]);
  return (parseTurnLabel(label ?? undefined)?.sources ?? []).flatMap(
    (source) =>
      source.kind === 'live' || listed.has(source.recordId)
        ? []
        : [source.recordId],
  );
};

/**
 * Every record an answer's words may rest on: what its own run read, what the earlier answers it was given used, in any
 * way, and what only its label names. Undefined when a list is not known in full, or names something other than a record.
 */
export function allBehind(row: {
  label?: unknown;
  sourcesRead?: unknown;
  sourcesGiven?: unknown;
}): string[] | undefined {
  const read = allItRead(row.sourcesRead);
  const given = parseSourcesGiven(row.sourcesGiven);
  if (
    read === undefined ||
    given?.complete !== true ||
    given.readCut === true ||
    given.urls !== undefined
  )
    return undefined;
  return [...new Set([...read, ...namedByLabelAlone(row), ...idsNamed(given)])];
}

/**
 * The records an answer's run read whose deletion takes the answer's text along. One only its figures rest on
 * (`SourcesRead.tallied`) is none of them. Nor is one it only counted
 * (`SourcesRead.counted`), where its lists name all it rests on and no earlier answer it was given had
 * read it: its text may repeat that one. Lists that can't say so name every record.
 */
export function recordsBehindText(row: {
  sourcesRead?: unknown;
  sourcesGiven?: unknown;
}): string[] {
  const { recordIds: stored, tallied } = (row.sourcesRead ?? {}) as {
    recordIds?: unknown;
    tallied?: unknown;
  };
  const ids = readByAsker({
    recordIds: Array.isArray(stored) ? stored.map((id) => String(id)) : [],
    tallied: countedIds(tallied),
  });
  const counted = new Set(parseSourcesRead(row.sourcesRead)?.counted);
  if (counted.size === 0) return ids;
  const given = parseSourcesGiven(row.sourcesGiven);
  if (given === undefined || !listsAllGiven(given)) return ids;
  const told = new Set(idsTold(given));
  return ids.filter((id) => !counted.has(id) || told.has(id));
}

/** Whether an answer loses its text once the `gone` records are deleted, by what its run read (`recordsBehindText`). */
export const readsDeleted = (
  row: Parameters<typeof recordsBehindText>[0],
  gone: ReadonlySet<string>,
): boolean => recordsBehindText(row).some((id) => gone.has(id));

/** `given` for a turn whose question picked `picks`, of which `closed` were not open to its asker as they asked. */
export function withPicksClosed(
  given: SourcesGiven,
  picks: readonly string[],
  closed: readonly string[],
): SourcesGiven {
  const { unopened, ...rest } = given;
  const now = new Set(picks);
  return joinSourcesGiven([
    {
      ...rest,
      // Closed to an earlier turn and open to this one: it counts for this one.
      unopened: [...(unopened ?? []).filter((id) => !now.has(id)), ...closed],
    },
  ]);
}

/**
 * What the answers a turn was given used, beside those of an answer it leaves (a regenerate). Its model was not given
 * that answer, so its asker is judged without it; an engine that kept its own conversation may still hold it, so it
 * counts for everyone else.
 */
export function withSourcesLeft(
  given: SourcesGiven,
  left: SourcesGiven,
): SourcesGiven {
  const read = [...left.recordIds, ...(left.read ?? [])];
  return joinSourcesGiven([
    given,
    {
      recordIds: [],
      read,
      ...(left.counted !== undefined && { counted: left.counted }),
      ...(left.tallied !== undefined && { tallied: left.tallied }),
      mayLack: read,
      ...((left.readCut === true ||
        !left.complete ||
        (left.urls ?? []).length > 0) && { readCut: true as const }),
      ...(left.allNamed === true && { allNamed: true as const }),
      ...memoriesOf([left]),
      complete: true,
    },
  ]);
}

/**
 * `value` as someone other than its asker is judged by it: all its runs read counts for them, whoever read it. What a
 * service agent read (`asAgents`) is not told apart; a copy says it beside this (`sourcesOfCopy`). `inChat`: for a later
 * answer of the same chat, where `olderText` still holds; a copy goes without it.
 */
export function sourcesGivenToOthers(
  value: unknown,
  inChat = false,
): SourcesGiven | undefined {
  const given = parseSourcesGiven(value);
  if (given === undefined) return undefined;
  // Nobody else is judged by the earlier answers of the chat: too many to keep is unknown to them.
  const {
    read,
    readCut,
    allNamed,
    olderText,
    unopened,
    mayLack: _mayLack,
    tooMany: _tooMany,
    asAgents: _asAgents,
    counted,
    tallied,
    ...rest
  } = given;
  // They had not asked for the figures: what those rest on counts for them.
  const onlyCounted = [...(counted ?? []), ...(tallied ?? [])];
  const said = onlyCounted.length > 0 && { counted: onlyCounted };
  const known = allNamed === true && { allNamed };
  const older = inChat && olderText === true;
  return joinSourcesGiven([
    { ...rest, ...said, ...known },
    { recordIds: [], picked: unopened ?? [], complete: true },
    {
      recordIds: read ?? [],
      ...said,
      complete: readCut !== true || older,
      ...known,
      ...(older && { readCut: true as const, olderText }),
    },
  ]);
}

/** What an answer's row says its run read and was given. */
export interface AnswerSources {
  sourcesRead?: unknown;
  sourcesGiven?: unknown;
}

/**
 * An answer's sources as another person's copy of it keeps them. The copy's owner is judged by all its run read, whoever
 * read it; beside that, it says what was read as a service agent, by agent (`asAgents`), so that the copy too stays only
 * while the agent can open it. `agents` are those its run may have read as; where none is known, the copy keeps the mark
 * itself, and stays closed.
 */
export function sourcesOfCopy(
  { sourcesRead, sourcesGiven }: AnswerSources,
  agents: readonly string[],
): AnswerSources {
  const own = [...(readAsAgent(sourcesRead) ?? [])];
  const asAgents = joinAgentSources([
    ...(parseSourcesGiven(sourcesGiven)?.asAgents ?? []),
    ...(own.length === 0
      ? []
      : agents.map((agentKey) => ({ agentKey, recordIds: own }))),
  ]);
  const given = sourcesGivenToOthers(sourcesGiven);
  return {
    sourcesRead: withTalliesCounted(
      own.length > 0 && agents.length === 0
        ? sourcesRead
        : withoutReadAsAgent(sourcesRead),
    ),
    sourcesGiven:
      asAgents.length === 0
        ? given
        : { ...(given ?? { recordIds: [], complete: false }), asAgents },
  };
}
