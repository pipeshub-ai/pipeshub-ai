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

/** Why a follow-up of a question marked `limitedFurther` is refused: without those limits it would search more. */
export const LIMITS_NOT_KEPT_MESSAGE =
  "The last question in this chat was limited by people or entity filters that a follow-up can't repeat. Start a new chat to go on.";

/** Why a follow-up of a question that says it was limited, and to nothing it names, is refused outside a project. */
export const PLACES_NOT_KEPT_MESSAGE =
  "This chat was limited to sources that a follow-up can't repeat. Start a new chat, or choose sources for this one in PipesHub first.";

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
 * The sources a stored question was asked with, for the next one. One stored without its id is left out, and the
 * question is refused when that leaves none. Whether one with an id can still be read is the AI service's to say
 * (`selection_scope.py`), as for any other caller's sources.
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
    if (inProject)
      return { apps: [], kb: [], narrowed: allTurnedOff(stored, inProject) };
    // The chat was limited, to nothing this question names: in a project it has left, or while no pick could be opened.
    if (stored.narrowed !== undefined)
      throw new UnprocessableEntityError(PLACES_NOT_KEPT_MESSAGE);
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
  // Sources nobody narrowed are asked for as the page does, with empty lists: the project is read as it is now. The
  // stored ones are only what was shown, and hold once the chat has left the project.
  const projectsOwn = inProject && appliedFilters.narrowed === false;
  const filters: Record<string, unknown> = projectsOwn
    ? { apps: [], kb: [] }
    : Object.fromEntries(
        LISTS.flatMap((key) =>
          appliedFilters[key]
            ? [[key, appliedFilters[key].map((node) => node.id)]]
            : [],
        ),
      );
  // With no source to name, the project is what the question keeps to, also when it can't be loaded.
  if (projectsOwn || (inProject && nodesOf(appliedFilters).length === 0))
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

/**
 * Whether a question says which sources its chat is on. One without a list (as one asked of the web) does not, and
 * one that only names some does not either, unless it is marked.
 */
const saysPlaces = (stored: IAppliedFilters): boolean =>
  stored.narrowed !== undefined ||
  nodesOf(stored).some(isPicked) ||
  (nodesOf(stored).length === 0 && LISTS.some((key) => stored[key] != null));

/**
 * Whether a question names every source an older one picked, so that they may be picked still: a row from before
 * `picked: false` does not tell a source that is also picked from one that is only named. A pick stored without its id
 * can't be looked for, so it may be picked still.
 */
const mayHoldPicksOf = (
  later: IAppliedFilters,
  older: IAppliedFilters,
): boolean => {
  const named = new Set(
    nodesOf(later)
      .filter((node) => node?.picked !== false)
      .map((node) => node?.id),
  );
  const picked = nodesOf(older).filter(isPicked);
  return (
    picked.length > 0 &&
    (!picked.every(hasId) || picked.every((node) => named.has(node?.id)))
  );
};

/**
 * The question whose sources a follow-up keeps to, among the caller's own (newest first); undefined when none of them
 * says. It is the newest one that says which sources the chat is on. Later ones that don't say are passed over
 * - in a project, always: they asked in what the chat was on;
 * - outside one, when the deciding question was asked in a project the chat has left. Those later ones may have been
 *   asked there too, and nothing stored tells, so the narrower reading stands;
 * - outside one otherwise, only while each of them names every source it picked. Any other shows that the chat was on
 *   no sources of its own by then.
 */
export const decidingQuestion = (
  own: readonly IAppliedFilters[],
  inProject: boolean,
): IAppliedFilters | undefined => {
  const at = own.findIndex(saysPlaces);
  const deciding = own[at];
  if (!deciding || inProject || deciding.narrowed !== undefined)
    return deciding;
  return own.slice(0, at).every((later) => mayHoldPicksOf(later, deciding))
    ? deciding
    : {};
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
    const own: IAppliedFilters[] = [];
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
      own.push(
        ...rows
          .map(({ dto }) => dto)
          .filter(
            (row) =>
              startsTurn(row as Parameters<typeof startsTurn>[0]) &&
              rowAuthorOf(row, idOf(session.session.userId)) === userId,
          )
          .map((row) => row.appliedFilters ?? {}),
      );
      places = decidingQuestion(own, inProject);
      if (rows.length < QUESTIONS_PER_READ) break;
    }
    if (own[0]?.limitedFurther === true)
      throw new UnprocessableEntityError(LIMITS_NOT_KEPT_MESSAGE);
    if (own.length > 0 || inProject) {
      // Dates sent with this question win over the stored ones.
      req.body = {
        ...body,
        ...requestScopeOf(withPlacesOf(own[0] ?? {}, places ?? {}), inProject),
        ...turnDatesOf(body),
      };
    }
    next();
  } catch (error: unknown) {
    next(error);
  }
}
