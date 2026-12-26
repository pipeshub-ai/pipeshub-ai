import { NextFunction, Response } from 'express';
import { getCurrentOrgId } from '../../../libs/context/orgContext';
import { UnprocessableEntityError } from '../../../libs/errors/http.errors';
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import { turnDatesOf } from '../../../libs/validators/turn-dates';
import { mcpSurface } from '../../agent-harness/transport/chat-turn-route';
import { idOf, rowAuthorOf } from '../services/conversation/privacy/visibility';
import type {
  IAppliedFilterNode,
  IAppliedFilters,
} from '../types/conversation.interfaces';
import { SELECTION_EMPTY_MESSAGE } from './project-context';
import { startsTurn } from './viewer-redaction';

const APP_LISTS = ['apps', 'kb'] as const;
const BELOW_APP_LISTS = ['recordGroups', 'records', 'recordsExact'] as const;
const LISTS = [...APP_LISTS, ...BELOW_APP_LISTS];
const QUESTIONS_PER_READ = 50;

type StoredNode = Partial<IAppliedFilterNode> | null;

const nodesOf = (stored: IAppliedFilters): StoredNode[] =>
  LISTS.flatMap((key) => stored[key] ?? []);

/** A source the chat is limited to: one only named with @ was for that question alone. */
const isPicked = (node: StoredNode): boolean =>
  node?.mentioned !== true || node.picked === true;

/** A source is asked with by its id; one stored without it can't be opened. */
const hasId = (node: StoredNode): boolean =>
  typeof node?.id === 'string' && node.id !== '';

/** A picked source as the follow-up stores it: named in that question, not in this one. */
const asPicked = (node: IAppliedFilterNode): IAppliedFilterNode => {
  if (node.picked !== true) return node;
  const { mentioned: _mentioned, picked: _picked, ...rest } = node;
  return rest;
};

/** Whether a question was asked in a project, also one the chat has left since: only those say if they were narrowed. */
const isOfProject = (stored: IAppliedFilters, inProject: boolean): boolean =>
  inProject || stored.narrowed !== undefined;

/**
 * Whether a question was asked with every source turned off. A project chat's question says so (`narrowed`), or, on an
 * older row, holds empty lists.
 */
const allTurnedOff = (stored: IAppliedFilters, inProject: boolean): boolean =>
  !nodesOf(stored).some(isPicked) &&
  (stored.narrowed === true ||
    (inProject &&
      stored.narrowed === undefined &&
      nodesOf(stored).length === 0 &&
      LISTS.some((key) => stored[key] != null)));

/**
 * The sources a stored question was asked with, for the next one. One that can't be opened is left out, and the
 * question is refused when that leaves none.
 */
const placesOf = (
  stored: IAppliedFilters,
  inProject: boolean,
): IAppliedFilters => {
  const nodes = nodesOf(stored);
  const picked = nodes.filter(isPicked);
  if (!picked.some(hasId)) {
    // A project's own sources that nobody narrowed are the project's to give.
    if (picked.length > 0 && !(inProject && stored.narrowed === false))
      throw new UnprocessableEntityError(SELECTION_EMPTY_MESSAGE);
    if (isOfProject(stored, inProject))
      return { apps: [], kb: [], narrowed: allTurnedOff(stored, inProject) };
    // Empty lists beside named sources, or on a row from before a missing list was kept absent, are no choice of none.
    if (nodes.length > 0 || BELOW_APP_LISTS.some((key) => stored[key] != null))
      return {};
  }
  return {
    ...Object.fromEntries(
      LISTS.flatMap((key) =>
        stored[key] == null
          ? []
          : [
              [
                key,
                stored[key]
                  .filter((node) => isPicked(node) && hasId(node))
                  .map(asPicked),
              ],
            ],
      ),
    ),
    ...(stored.narrowed !== undefined && { narrowed: stored.narrowed }),
  };
};

/** The request fields that ask with a stored question's sources, people and dates again, as the page does on reopening. */
export const requestScopeOf = (
  stored: IAppliedFilters,
  inProject = false,
): Record<string, unknown> => {
  // Stored with this question, so the next follow-up finds the people too: from `filters` alone they are not stored.
  const appliedFilters = placesOf(stored, inProject);
  const filters: Record<string, unknown> = Object.fromEntries(
    LISTS.flatMap((key) =>
      appliedFilters[key]
        ? [[key, appliedFilters[key].map((node) => node.id)]]
        : [],
    ),
  );
  // With no source to name, the project is what the question keeps to, also when it can't be loaded.
  if (isOfProject(stored, inProject) && nodesOf(appliedFilters).length === 0)
    filters.strictScope = true;
  if (stored.people?.length) {
    filters.people = stored.people.map(({ roles, ids }) => ({ roles, ids }));
    appliedFilters.people = stored.people;
  }
  return {
    ...(Object.keys(filters).length > 0 && { filters, appliedFilters }),
    // Empty lists alone name nothing in a project; this says that none is wanted.
    ...(allTurnedOff(stored, inProject) && { noSources: true }),
    ...turnDatesOf(stored),
  };
};

/** Whether a question says which sources its chat is on: one that only names some does not, unless it is marked. */
const saysPlaces = (stored: IAppliedFilters): boolean =>
  stored.narrowed !== undefined ||
  nodesOf(stored).length === 0 ||
  nodesOf(stored).some(isPicked);

/**
 * Whether a question names every source an older one picked. Rows from before `picked` do not tell a source that is
 * also picked from one that is only named, so the older pick still stands then.
 */
const namesPicksOf = (
  latest: IAppliedFilters,
  older: IAppliedFilters,
): boolean => {
  const named = new Set(nodesOf(latest).map((node) => node?.id));
  const picked = nodesOf(older).filter(isPicked);
  return (
    picked.length > 0 &&
    picked.every((node) => hasId(node) && named.has(node?.id))
  );
};

/** `latest` with the sources of `older`. */
const withPlacesOf = (
  latest: IAppliedFilters,
  older: IAppliedFilters,
): IAppliedFilters => ({
  ...Object.fromEntries(
    [...LISTS, 'narrowed' as const].flatMap((key) =>
      older[key] === undefined ? [] : [[key, older[key]]],
    ),
  ),
  ...(latest.people && { people: latest.people }),
  ...turnDatesOf(latest),
});

/**
 * A follow-up of the `pipeshub_chat` tool, which can't send sources: it keeps to those of the caller's own last
 * question in the chat, as the page does. Any other caller's missing `filters` still means no narrowing.
 * A failed read fails the turn: going on would search wider than the person chose.
 */
export async function keepChatScopeForMcp(
  req: AuthenticatedUserRequest,
  _res: Response,
  next: NextFunction,
): Promise<void> {
  const body = req.body as Record<string, unknown>;
  const userId: unknown = req.user?.userId;
  const orgId = getCurrentOrgId();
  const sessionId = req.params['conversationId'];
  if (
    mcpSurface(req) === null ||
    body.filters != null ||
    typeof userId !== 'string' ||
    !orgId ||
    !sessionId
  ) {
    next();
    return;
  }
  try {
    const repo = getConversationRepository();
    const session = await repo.findHarnessSession(sessionId, orgId);
    const inProject =
      session?.sessionType !== 'agent' && session?.session.projectId != null;
    let latest: IAppliedFilters | undefined;
    let places: IAppliedFilters | undefined;
    // To the start of the chat if need be: others may have asked since, and stopping early would search everything.
    for (let skip = 0; session && !places; skip += QUESTIONS_PER_READ) {
      const rows = await repo.listMessages(sessionId, {
        orgId,
        order: 'desc',
        skip,
        limit: QUESTIONS_PER_READ,
        messageTypes: ['user_query'],
      });
      const own = rows
        .map(({ dto }) => dto)
        .filter(
          (row) =>
            startsTurn(row as Parameters<typeof startsTurn>[0]) &&
            rowAuthorOf(row, idOf(session.session.userId)) === userId,
        )
        .map((row) => row.appliedFilters);
      if (own.length > 0) latest ??= own[0] ?? {};
      // In a project a question without a scope (one asked of the web) says nothing of the chat's sources.
      const deciding = own.findIndex((stored) =>
        stored ? saysPlaces(stored) : !inProject,
      );
      if (deciding >= 0) places = own[deciding] ?? {};
      if (rows.length < QUESTIONS_PER_READ) break;
    }
    // Outside a project a question that only names sources decides, unless the older pick may be among them.
    if (
      !inProject &&
      latest &&
      !saysPlaces(latest) &&
      !namesPicksOf(latest, places ?? {})
    )
      places = latest;
    if (latest || inProject) {
      // Dates sent with this question win over the stored ones.
      req.body = {
        ...body,
        ...requestScopeOf(withPlacesOf(latest ?? {}, places ?? {}), inProject),
        ...turnDatesOf(body),
      };
    }
    next();
  } catch (error: unknown) {
    next(error);
  }
}
