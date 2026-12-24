import { readAsAgent, withoutReadAsAgent } from './sources-read';

/**
 * The sources of the earlier answers an answer's run was given as the chat's history (`sourcesGiven` on its row). An
 * answer may repeat, translate or sum up what an earlier one said without reading or citing anything itself, so it is
 * judged by these as well as by its own. Decided when the turn's history is built, from the turns its model gets, and
 * kept apart from what the run read (`SourcesRead`) and from its citations: no list of sources shows them. Pure.
 */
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
   * Set beside `complete: false` when that is only because there were too many to keep. Its asker is then judged by the
   * earlier answers of their chat too, as an answer from before these were kept is: the answer goes once one of those
   * does.
   */
  tooMany?: true;
  /** A memory reached the run of one of those answers, or it can't say (`SourcesRead.memories`). */
  memories?: true;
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

/** The sources of every one of `parts`; incomplete when one of them is, or when there are too many to keep. */
/** Whether a file made of what `part` stands for names all it can repeat. */
const namesAllGiven = (part: SourcesGiven): boolean =>
  (part.complete && part.readCut !== true) || part.allNamed === true;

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
  const overRead = read.length > MAX_READ_GIVEN;
  // The ids the asker could open go first: those are the ones a file of theirs must name.
  const kept = overRead
    ? sorted(
        [
          ...read.filter((id) => opened.has(id)),
          ...read.filter((id) => !opened.has(id)),
        ].slice(0, MAX_READ_GIVEN),
      )
    : read;
  const mayLack = kept.filter((id) => !opened.has(id));
  const cut = over || overRead || all.some((part) => part.readCut === true);
  const complete = !over && all.every((part) => part.complete);
  const allNamed = !over && !overRead && all.every(namesAllGiven);
  return {
    recordIds: over ? recordIds.slice(0, MAX_SOURCES_GIVEN) : recordIds,
    ...(!over && urls.length > 0 && { urls }),
    ...(!over && picked.length > 0 && { picked }),
    ...(!over && unopened.length > 0 && { unopened }),
    ...(kept.length > 0 && { read: kept }),
    // Past the limit an agent's ids go: the chat's earlier answers decide in their place.
    ...(!over && asAgents.length > 0 && { asAgents }),
    ...(mayLack.length > 0 && { mayLack }),
    ...(cut && { readCut: true as const }),
    ...(allNamed && (cut || !complete) && { allNamed: true as const }),
    ...(tooMany && { tooMany }),
    ...(all.some((part) => part.memories === true) && {
      memories: true as const,
    }),
    complete,
  };
}

/**
 * What a run is told of its history, for the files it makes: a file can repeat an earlier answer as an answer can, and
 * opens with these records. Whoever reads the file, what those runs read counts, used or not; the used ones go first,
 * so a file that can't keep them all keeps those. `mayLack` are those the file's owner may never have been able to open.
 * Never shown.
 */
export function sourcesGivenToRun(
  given: SourcesGiven,
): Pick<SourcesGiven, 'recordIds' | 'mayLack' | 'complete'> {
  return {
    recordIds: [...new Set([...given.recordIds, ...(given.read ?? [])])],
    ...(given.mayLack !== undefined && { mayLack: given.mayLack }),
    complete: namesAllGiven(given),
  };
}

/** The records of `given` its asker could open when the turn started, those the answers used first. */
export function openedByAsker(given: SourcesGiven): string[] {
  const lack = new Set(given.mayLack ?? []);
  return [
    ...given.recordIds,
    ...(given.read ?? []).filter((id) => !lack.has(id)),
  ];
}

/**
 * `given` for a run that also got an answer written after it was made, whose sources it does not name: the asker is
 * judged by their chat's earlier answers (`tooMany`), and it is unconfirmed for everyone else.
 */
export function withLaterAnswer(given: SourcesGiven): SourcesGiven {
  const { allNamed: _allNamed, ...rest } = given;
  return {
    ...rest,
    readCut: true,
    ...((given.complete || given.tooMany === true) && {
      tooMany: true as const,
    }),
    complete: false,
  };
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
  if (
    recordIds === undefined ||
    urls === undefined ||
    picked === undefined ||
    unopened === undefined ||
    read === undefined ||
    asAgents === undefined ||
    mayLack === undefined
  )
    return { recordIds: [], readCut: true, complete: false };
  return {
    recordIds,
    ...(urls.length > 0 && { urls }),
    ...(picked.length > 0 && { picked }),
    ...(unopened.length > 0 && { unopened }),
    ...(read.length > 0 && { read }),
    ...(asAgents.length > 0 && { asAgents }),
    ...(mayLack.length > 0 && { mayLack }),
    ...(given.readCut === true && { readCut: true as const }),
    ...(given.allNamed === true && { allNamed: true as const }),
    ...(given.tooMany === true &&
      given.complete !== true && { tooMany: true as const }),
    ...(given.memories === true && { memories: true as const }),
    complete: given.complete === true,
  };
}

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
      mayLack: read,
      ...((left.readCut === true ||
        !left.complete ||
        (left.urls ?? []).length > 0) && { readCut: true as const }),
      ...(left.allNamed === true && { allNamed: true as const }),
      ...(left.memories === true && { memories: true as const }),
      complete: true,
    },
  ]);
}

/**
 * `value` as someone other than its asker is judged by it: all its runs read counts for them, whoever read it. What a
 * service agent read (`asAgents`) is not told apart; a copy says it beside this (`sourcesOfCopy`).
 */
export function sourcesGivenToOthers(value: unknown): SourcesGiven | undefined {
  const given = parseSourcesGiven(value);
  if (given === undefined) return undefined;
  // Nobody else is judged by the earlier answers of the chat: too many to keep is unknown to them.
  const {
    read,
    readCut,
    allNamed,
    unopened,
    mayLack: _mayLack,
    tooMany: _tooMany,
    asAgents: _asAgents,
    ...rest
  } = given;
  const known = allNamed === true && { allNamed };
  return joinSourcesGiven([
    { ...rest, ...known },
    { recordIds: [], picked: unopened ?? [], complete: true },
    { recordIds: read ?? [], complete: readCut !== true, ...known },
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
    sourcesRead:
      own.length > 0 && agents.length === 0
        ? sourcesRead
        : withoutReadAsAgent(sourcesRead),
    sourcesGiven:
      asAgents.length === 0
        ? given
        : { ...(given ?? { recordIds: [], complete: false }), asAgents },
  };
}
