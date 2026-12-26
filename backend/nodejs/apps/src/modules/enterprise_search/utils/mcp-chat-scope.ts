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
  if (allTurnedOff(stored, inProject))
    return { apps: [], kb: [], narrowed: true };
  // Nobody narrowed this project chat: it goes on with the project's own sources.
  if (inProject && stored.narrowed === false) return {};
  const nodes = nodesOf(stored);
  const picked = nodes.filter(isPicked);
  if (picked.length > 0 && !picked.some(hasId))
    throw new UnprocessableEntityError(SELECTION_EMPTY_MESSAGE);
  // Empty lists beside named sources, or on a row from before a missing list was kept absent, are no choice of none.
  if (
    picked.length === 0 &&
    (nodes.length > 0 || BELOW_APP_LISTS.some((key) => stored[key] != null))
  )
    return {};
  const places: IAppliedFilters = {};
  for (const key of LISTS) {
    const list = stored[key];
    if (list == null) continue;
    places[key] = list
      .filter((node) => isPicked(node) && hasId(node))
      .map(asPicked);
  }
  if (Object.keys(places).length > 0 && stored.narrowed !== undefined)
    places.narrowed = stored.narrowed;
  return places;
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

/** Whether a project chat's question says which sources the chat is on: an older one that only names some does not. */
const saysPlaces = (stored: IAppliedFilters): boolean =>
  stored.narrowed !== undefined ||
  nodesOf(stored).length === 0 ||
  nodesOf(stored).some(isPicked);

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
    let scope: IAppliedFilters | undefined;
    // To the start of the chat if need be: others may have asked since, and stopping early would search everything.
    for (let skip = 0; session; skip += QUESTIONS_PER_READ) {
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
        );
      if (latest === undefined && own[0]) {
        latest = own[0].appliedFilters;
        if (!latest) break;
      }
      const deciding = own.find(
        ({ appliedFilters }) =>
          appliedFilters && (!inProject || saysPlaces(appliedFilters)),
      )?.appliedFilters;
      if (latest && deciding) scope = withPlacesOf(latest, deciding);
      if (scope || rows.length < QUESTIONS_PER_READ) break;
    }
    scope ??= latest;
    if (scope) {
      // Dates sent with this question win over the stored ones.
      req.body = {
        ...body,
        ...requestScopeOf(scope, inProject),
        ...turnDatesOf(body),
      };
    }
    next();
  } catch (error: unknown) {
    next(error);
  }
}
