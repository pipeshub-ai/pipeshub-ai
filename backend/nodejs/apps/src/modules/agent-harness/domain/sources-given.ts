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
   * Record ids those runs read without using them in what they show, or read as a service agent's own identity: the
   * person who asked reads those answers without them, and so any answer given them. They count for everyone else.
   */
  read?: string[];
  /**
   * Not all those runs read is named (a connector action, code, a live item, an incomplete list, or too many ids to
   * keep): the answer is unconfirmed for everyone but its asker.
   */
  readCut?: true;
  /** False when the run was given a source these do not name: the answer is then unconfirmed for every reader. */
  complete: boolean;
}

/** Ids and addresses an answer keeps at most; past it none is kept and the answer is unconfirmed. */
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

/** The sources of every one of `parts`; incomplete when one of them is, or when there are too many to keep. */
export function joinSourcesGiven(
  parts: Iterable<SourcesGiven | undefined>,
): SourcesGiven {
  const all = [...parts].filter(
    (part): part is SourcesGiven => part !== undefined,
  );
  const recordIds = sorted(all.flatMap((part) => part.recordIds));
  const urls = sorted(all.flatMap((part) => part.urls ?? []));
  const picked = sorted(all.flatMap((part) => part.picked ?? []));
  if (recordIds.length + urls.length + picked.length > MAX_SOURCES_GIVEN)
    return { recordIds: [], readCut: true, complete: false };
  const used = new Set(recordIds);
  const read = sorted(
    all.flatMap((part) => part.read ?? []).filter((id) => !used.has(id)),
  );
  const cut =
    read.length > MAX_READ_GIVEN || all.some((part) => part.readCut === true);
  return {
    recordIds,
    ...(urls.length > 0 && { urls }),
    ...(picked.length > 0 && { picked }),
    ...(cut ? { readCut: true as const } : read.length > 0 && { read }),
    complete: all.every((part) => part.complete),
  };
}

/**
 * What a run is told of its history, for the files it makes: a file can repeat an earlier answer as an answer can, and
 * opens with these records. Whoever reads the file, what those runs read counts, used or not. Never shown.
 */
export function sourcesGivenToRun(
  given: SourcesGiven,
): Pick<SourcesGiven, 'recordIds' | 'complete'> {
  return {
    recordIds: sorted([...given.recordIds, ...(given.read ?? [])]),
    complete: given.complete && given.readCut !== true,
  };
}

/** A stored `sourcesGiven`; undefined when the row has none (written before it was recorded), incomplete when malformed. */
export function parseSourcesGiven(value: unknown): SourcesGiven | undefined {
  if (value === undefined || value === null) return undefined;
  const given = value as Record<string, unknown>;
  const recordIds = texts(given.recordIds);
  const urls = texts(given.urls ?? []);
  const picked = texts(given.picked ?? []);
  const read = texts(given.read ?? []);
  if (
    recordIds === undefined ||
    urls === undefined ||
    picked === undefined ||
    read === undefined
  )
    return { recordIds: [], readCut: true, complete: false };
  return {
    recordIds,
    ...(urls.length > 0 && { urls }),
    ...(picked.length > 0 && { picked }),
    ...(read.length > 0 && { read }),
    ...(given.readCut === true && { readCut: true as const }),
    complete: given.complete === true,
  };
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
  return joinSourcesGiven([
    given,
    {
      recordIds: [],
      read: [...left.recordIds, ...(left.read ?? [])],
      ...((left.readCut === true ||
        !left.complete ||
        (left.urls ?? []).length > 0) && { readCut: true as const }),
      complete: true,
    },
  ]);
}

/** `value` as a copy for someone other than its asker keeps it: all its runs read counts for them. */
export function sourcesGivenToOthers(value: unknown): SourcesGiven | undefined {
  const given = parseSourcesGiven(value);
  if (given === undefined) return undefined;
  const { read, readCut, ...rest } = given;
  return joinSourcesGiven([
    rest,
    { recordIds: read ?? [], complete: readCut !== true },
  ]);
}
