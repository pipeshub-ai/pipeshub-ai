import { createHmac } from 'crypto';
import { requestHasKnowledgeLimit } from '../../../libs/context/request-context';
import {
  BadRequestError,
  ForbiddenError,
  ServiceUnavailableError,
} from '../../../libs/errors/http.errors';
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { idOf } from '../../../libs/repositories/ids';
import { AppConfig } from '../../tokens_manager/config/config';
import {
  connectionLimitOf,
  readableRecordIds,
  viewerOf,
} from '../../enterprise_search/utils/viewer-redaction';
import type { IAppliedFilterNode } from '../../enterprise_search/types/conversation.interfaces';
import { PROJECT_SCOPE_MAX_IDS } from '../constants/constants';
import type {
  IProjectAppliedFilters,
  IProjectKnowledgeScope,
} from '../types/project.interfaces';
import {
  isSourceHandle,
  PROJECT_SOURCE_KEYS,
  SOURCE_HANDLE_PREFIX,
} from './saved-source-names';

/**
 * How long a project answer waits for the access check. Past it every name is left out (the client then looks the
 * sources up one by one, as for a source saved without a name); the page is not held up for it.
 */
export const SOURCE_NAMES_TIMEOUT_MS = 3000;

/**
 * A project source as the caller is sent it. One they can't open is a stand-in (`sourceHandle`) with an empty name;
 * `unavailable` says the check answered that it is closed or gone, its absence that the check could not answer.
 */
export type ShownSourceNode = IAppliedFilterNode & { unavailable?: true };

type WithSources = {
  _id: unknown;
  knowledgeScope?: IProjectKnowledgeScope;
  appliedFilters?: IProjectAppliedFilters;
};

type SourceKey = (typeof PROJECT_SOURCE_KEYS)[number];

/** Node type of a stand-in: what the source is stays unsaid. */
const HIDDEN_NODE_TYPE = 'hidden';

/**
 * What stands for a source the caller can't open: the same on every read of this project, so it can be sent back or
 * removed, and keyed, so an id someone guesses can't be compared with it.
 */
export function sourceHandle(
  appConfig: AppConfig,
  projectId: unknown,
  sourceId: string,
): string {
  const digest = createHmac('sha256', appConfig.scopedJwtSecret)
    .update(`project-source\u0000${idOf(projectId)}\u0000${sourceId}`)
    .digest('hex');
  return `${SOURCE_HANDLE_PREFIX}${digest.slice(0, 32)}`;
}

function sourceIdsOf(project: Omit<WithSources, '_id'>): Set<string> {
  const ids = new Set<string>();
  for (const key of PROJECT_SOURCE_KEYS) {
    for (const id of project.knowledgeScope?.[key] ?? []) if (id) ids.add(id);
    for (const node of project.appliedFilters?.[key] ?? [])
      if (node.id) ids.add(node.id);
  }
  return ids;
}

/** Verdicts of earlier checks for one reader, relied on until `until` (the access answer's own `validUntil`). */
type SeenVerdicts = { until: number; open: Set<string>; closed: Set<string> };

// A project page, its list and each change to it ask about the same sources: one check of them stands for the
// reader as long as the access answer says it holds (30 s), so only the first of those reads waits for it.
const SOURCE_VERDICT_READERS_MAX = 5000;
const SOURCE_VERDICT_IDS_MAX = 5000;
const SOURCE_VERDICT_FALLBACK_MS = 30_000;
const seenByReader = new Map<string, SeenVerdicts>();

/** Drops every remembered verdict. For tests. */
export function forgetSourceVerdicts(): void {
  seenByReader.clear();
}

function rememberedFor(key: string | undefined): SeenVerdicts | undefined {
  if (key === undefined) return undefined;
  const seen = seenByReader.get(key);
  if (!seen) return undefined;
  if (seen.until <= Date.now()) {
    seenByReader.delete(key);
    return undefined;
  }
  return seen;
}

function remember(
  key: string,
  earlier: SeenVerdicts | undefined,
  answer: { open: string[]; closed: string[]; until: number },
): void {
  const keep =
    earlier !== undefined &&
    earlier.open.size +
      earlier.closed.size +
      answer.open.length +
      answer.closed.length <=
      SOURCE_VERDICT_IDS_MAX;
  const seen: SeenVerdicts = keep
    ? {
        until: Math.min(earlier.until, answer.until),
        open: earlier.open,
        closed: earlier.closed,
      }
    : { until: answer.until, open: new Set(), closed: new Set() };
  for (const id of answer.open) seen.open.add(id);
  for (const id of answer.closed) seen.closed.add(id);
  seenByReader.delete(key);
  seenByReader.set(key, seen);
  if (seenByReader.size > SOURCE_VERDICT_READERS_MAX) {
    const oldest = seenByReader.keys().next().value;
    if (oldest !== undefined) seenByReader.delete(oldest);
  }
}

/**
 * Which of these sources the caller can open now, by the same access check as search. An id in neither set got no
 * answer.
 *
 * A reader's verdicts are kept for as long as the access answer says it holds, and only the sources not yet
 * answered for them are asked about; a check that failed, and a token limited to some sources, leave nothing kept.
 * With `fresh` every id is asked, so how long the answer takes does not tell which ids were asked before.
 */
async function sourceVerdicts(
  appConfig: AppConfig,
  req: AuthenticatedUserRequest,
  orgId: string,
  ids: Set<string>,
  fresh = false,
): Promise<{ open: Set<string>; closed: Set<string> }> {
  if (ids.size === 0) return { open: new Set(), closed: new Set() };
  const userId: unknown = req.user?.userId;
  const connectionLimit = connectionLimitOf(req.user);
  // A token limited to some sources is answered for that token alone, so its verdicts are not kept for the reader.
  const key =
    !fresh &&
    typeof userId === 'string' &&
    userId !== '' &&
    orgId !== '' &&
    connectionLimit === null &&
    !requestHasKnowledgeLimit()
      ? `${orgId}\u0000${userId}`
      : undefined;
  const earlier = rememberedFor(key);
  const open = new Set<string>();
  const closed = new Set<string>();
  const ask: string[] = [];
  for (const id of ids) {
    if (earlier?.open.has(id)) open.add(id);
    else if (earlier?.closed.has(id)) closed.add(id);
    else ask.push(id);
  }
  if (ask.length > 0) {
    const readable = await readableRecordIds(
      appConfig,
      viewerOf(userId, orgId, connectionLimit),
      ask,
      [],
      undefined,
      SOURCE_NAMES_TIMEOUT_MS,
      {},
      true, // a placeholder folder they may browse counts as open
    );
    const answer = { open: [] as string[], closed: [] as string[] };
    for (const id of ask) {
      if (readable.ids.has(id)) answer.open.push(id);
      // Asked and answered, and not readable: closed to this caller. Not answered: unknown, so in neither set.
      else if (readable.asked.has(`i:${id}`)) answer.closed.push(id);
    }
    for (const id of answer.open) open.add(id);
    for (const id of answer.closed) closed.add(id);
    if (key !== undefined && !readable.failed) {
      remember(key, earlier, {
        ...answer,
        until: readable.validUntil ?? Date.now() + SOURCE_VERDICT_FALLBACK_MS,
      });
    }
  }
  return { open, closed };
}

/**
 * The projects as the caller may see them: a source only when the caller can open it now (one request for every source
 * of every project given). One they can't open is sent as a stand-in, last in `records` whatever list it is stored in:
 * it still shows, and an editor can remove it, but nothing says its id, name, type or connector. When the check can't
 * answer, every source is sent that way: fail closed, and a list sent back loses nothing (`sourcesToSave`).
 *
 * The owner gets no exception: a source the owner can no longer open is as closed to them as to anyone.
 */
export async function withOpenableSourceNames<P extends WithSources>(
  appConfig: AppConfig,
  req: AuthenticatedUserRequest,
  orgId: string,
  projects: P[],
): Promise<P[]> {
  const idsOf = projects.map(sourceIdsOf);
  if (idsOf.every((ids) => ids.size === 0)) return projects;
  const { open, closed } = await sourceVerdicts(
    appConfig,
    req,
    orgId,
    new Set(idsOf.flatMap((ids) => [...ids])),
  );
  return projects.map((project, i) => {
    const hidden: ShownSourceNode[] = [...(idsOf[i] ?? [])]
      .filter((id) => !open.has(id))
      .map((id) => ({
        id: sourceHandle(appConfig, project._id, id),
        name: '',
        nodeType: HIDDEN_NODE_TYPE,
        connector: '',
        ...(closed.has(id) && { unavailable: true as const }),
      }))
      // By stand-in, so the order does not tell which list each one is stored in.
      .sort((a, b) => (a.id < b.id ? -1 : 1));
    if (hidden.length === 0) return project;
    const scope: IProjectKnowledgeScope = { ...project.knowledgeScope };
    const applied: IProjectAppliedFilters = { ...project.appliedFilters };
    for (const key of PROJECT_SOURCE_KEYS) {
      const ids = scope[key];
      if (ids) scope[key] = ids.filter((id) => open.has(id));
      const nodes = applied[key];
      if (nodes) applied[key] = nodes.filter((node) => open.has(node.id));
    }
    scope.records = [...(scope.records ?? []), ...hidden.map((n) => n.id)];
    applied.records = [...(applied.records ?? []), ...hidden];
    return { ...project, knowledgeScope: scope, appliedFilters: applied };
  });
}

/** The source lists of a save, as the caller sent them. */
export interface SentSources {
  knowledgeScope?: IProjectKnowledgeScope;
  appliedFilters?: IProjectAppliedFilters;
  /** Stand-ins of the sources to remove. */
  removeSources?: string[];
}

const CHECK_UNAVAILABLE_MESSAGE =
  "Sources can't be checked right now. Try again in a moment.";

/**
 * The lists to store for a save, and the ids sent that were left out of it.
 *
 * The lists sent replace only what the caller can open. A stored source they can't open stays, sent or not, until its
 * stand-in is named in `removeSources`; one whose stand-in is sent stays too, also when it has opened since. An id the
 * caller can't open changes nothing and is answered in `ignored`, the same whether the project holds it, it exists
 * elsewhere or it was made up: so a list seen earlier can be sent back, and a guessed id is told nothing about.
 */
export async function sourcesToSave(
  appConfig: AppConfig,
  req: AuthenticatedUserRequest,
  orgId: string,
  project: WithSources,
  sent: SentSources,
): Promise<{
  changes: Pick<SentSources, 'knowledgeScope' | 'appliedFilters'>;
  ignored: string[];
}> {
  const removed = new Set(sent.removeSources ?? []);
  // To such a token every source outside its limit is closed, also those the person can open.
  if (
    removed.size > 0 &&
    (requestHasKnowledgeLimit() || connectionLimitOf(req.user) !== null)
  ) {
    throw new ForbiddenError(
      "A token limited to some sources can't remove a source it can't open.",
    );
  }
  const sentIds = [...sourceIdsOf(sent)];
  const handles = new Set(sentIds.filter(isSourceHandle));
  const ids = new Set(sentIds.filter((id) => !isSourceHandle(id)));
  // One named for removal goes whether or not they can open it, so nothing is asked about it.
  const staying = [...sourceIdsOf(project)].filter(
    (id) => !removed.has(sourceHandle(appConfig, project._id, id)),
  );
  const asked =
    sent.knowledgeScope || sent.appliedFilters
      ? new Set([...ids, ...staying])
      : new Set<string>();
  const { open, closed } = await sourceVerdicts(
    appConfig,
    req,
    orgId,
    asked,
    true,
  );
  if (open.size + closed.size < asked.size) {
    throw new ServiceUnavailableError(CHECK_UNAVAILABLE_MESSAGE);
  }

  const merged = <T>(
    given: Partial<Record<SourceKey, T[]>> | undefined,
    stored: Partial<Record<SourceKey, T[]>> | undefined,
    id: (entry: T) => string,
  ): Partial<Record<SourceKey, T[]>> | undefined => {
    if (!given && removed.size === 0) return undefined;
    const out: Partial<Record<SourceKey, T[]>> = {};
    const taken = new Set<string>();
    for (const key of PROJECT_SOURCE_KEYS) {
      const list = given?.[key]?.filter((entry) => open.has(id(entry)));
      if (list) out[key] = list;
      for (const entry of list ?? []) taken.add(id(entry));
    }
    for (const key of PROJECT_SOURCE_KEYS) {
      const kept = (stored?.[key] ?? []).filter((entry) => {
        const handle = sourceHandle(appConfig, project._id, id(entry));
        if (removed.has(handle) || taken.has(id(entry))) return false;
        return !given || !open.has(id(entry)) || handles.has(handle);
      });
      if (kept.length > 0) out[key] = [...(out[key] ?? []), ...kept];
    }
    return out;
  };
  const knowledgeScope = merged<string>(
    sent.knowledgeScope,
    project.knowledgeScope,
    (id) => id,
  );
  const appliedFilters = merged<IAppliedFilterNode>(
    sent.appliedFilters,
    project.appliedFilters,
    (node) => node.id,
  );
  const total = PROJECT_SOURCE_KEYS.reduce(
    (count, key) => count + (knowledgeScope?.[key]?.length ?? 0),
    0,
  );
  if (total > PROJECT_SCOPE_MAX_IDS) {
    throw new BadRequestError(
      `A project may list at most ${String(PROJECT_SCOPE_MAX_IDS)} sources`,
    );
  }
  return {
    changes: {
      ...(knowledgeScope && { knowledgeScope }),
      ...(appliedFilters && { appliedFilters }),
    },
    ignored: [...ids].filter((id) => !open.has(id)),
  };
}

/** Refuses a new project's sources the caller can't open: missing or closed, the answer is the same. */
export async function assertSourcesOpen(
  appConfig: AppConfig,
  req: AuthenticatedUserRequest,
  orgId: string,
  sent: SentSources,
): Promise<void> {
  const ids = sourceIdsOf(sent);
  const { open, closed } = await sourceVerdicts(
    appConfig,
    req,
    orgId,
    ids,
    true,
  );
  if (open.size + closed.size < ids.size) {
    throw new ServiceUnavailableError(CHECK_UNAVAILABLE_MESSAGE);
  }
  if (closed.size > 0) {
    throw new BadRequestError(`Source(s) not found: ${[...closed].join(', ')}`);
  }
}
