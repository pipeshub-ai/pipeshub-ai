import { requestHasKnowledgeLimit } from '../../../libs/context/request-context';
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { AppConfig } from '../../tokens_manager/config/config';
import {
  connectionLimitOf,
  readableRecordIds,
  viewerOf,
} from '../../enterprise_search/utils/viewer-redaction';
import type { IAppliedFilterNode } from '../../enterprise_search/types/conversation.interfaces';
import type { IProjectAppliedFilters } from '../types/project.interfaces';
import { PROJECT_SOURCE_KEYS } from './saved-source-names';

/**
 * How long a project answer waits for the access check. Past it every name is left out (the client then looks the
 * sources up one by one, as for a source saved without a name); the page is not held up for it.
 */
export const SOURCE_NAMES_TIMEOUT_MS = 3000;

/**
 * A project source as the caller is sent it. `unavailable`: the caller can't open it (no access, or it is gone); its
 * name is then empty. An empty name without the flag means the check could not answer: nothing is known either way.
 */
export type ShownSourceNode = IAppliedFilterNode & { unavailable?: true };

type WithSources = { appliedFilters?: IProjectAppliedFilters };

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
 * The projects as the caller may see them: a source's saved name only when the caller can open that source now,
 * by the same access check as search (one request for every source of every project given). A source they can't
 * open keeps its id, type and connector, so it still shows (and an editor can remove it), named by nothing. When the
 * check can't answer, no name is sent at all: fail closed.
 *
 * The owner gets no exception: a source the owner can no longer open is as closed to them as to anyone.
 *
 * A reader's verdicts are kept for as long as the access answer says it holds, and only the sources not yet
 * answered for them are asked about; a check that failed, and a token limited to some sources, leave nothing kept.
 */
export async function withOpenableSourceNames<P extends WithSources>(
  appConfig: AppConfig,
  req: AuthenticatedUserRequest,
  orgId: string,
  projects: P[],
): Promise<P[]> {
  const ids = new Set<string>();
  for (const project of projects) {
    for (const key of PROJECT_SOURCE_KEYS) {
      for (const node of project.appliedFilters?.[key] ?? []) {
        if (node.id) ids.add(node.id);
      }
    }
  }
  if (ids.size === 0) return projects;
  const userId: unknown = req.user?.userId;
  const connectionLimit = connectionLimitOf(req.user);
  // A token limited to some sources is answered for that token alone, so its verdicts are not kept for the reader.
  const key =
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
  const shown = (node: IAppliedFilterNode): ShownSourceNode => {
    if (open.has(node.id)) return node;
    return closed.has(node.id)
      ? { ...node, name: '', unavailable: true }
      : { ...node, name: '' };
  };
  return projects.map((project) => {
    const applied = project.appliedFilters;
    if (!applied) return project;
    const next: IProjectAppliedFilters = { ...applied };
    for (const key of PROJECT_SOURCE_KEYS) {
      const nodes = applied[key];
      if (nodes) next[key] = nodes.map(shown);
    }
    return { ...project, appliedFilters: next };
  });
}

/** One project as the caller may see it; see `withOpenableSourceNames`. */
export async function withOpenableSourceNamesOne<P extends WithSources>(
  appConfig: AppConfig,
  req: AuthenticatedUserRequest,
  orgId: string,
  project: P,
): Promise<P> {
  const [shown] = await withOpenableSourceNames(appConfig, req, orgId, [
    project,
  ]);
  return shown as P;
}
