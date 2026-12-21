/**
 * The indexes a section of one project's chat list is read through on MongoDB, and the read that falls back to no
 * hint while such an index is not built yet. Shared by every list of a project's chats.
 */
import type { Types } from 'mongoose';
import { Logger } from '../../../services/logger.service';
import type { ConversationListSection } from '../types';

const logger = new Logger({ service: 'conversation-repository' });

/** The project list's index (`chat.session.schema.ts`): one project's chats, newest first. */
export const PROJECT_LIST_INDEX = {
  projectId: 1,
  orgId: 1,
  isDeleted: 1,
  lastActivityAt: -1,
  _id: -1,
} as const;

/** One person's chats in one project, newest first (`chat.session.schema.ts`): the `own` section of the project's list. */
export const OWN_PROJECT_CHATS_INDEX = {
  userId: 1,
  projectId: 1,
  orgId: 1,
  isDeleted: 1,
  lastActivityAt: -1,
  _id: -1,
} as const;

/**
 * A project's chats someone other than their creator may read, newest first (`chat.session.schema.ts`,
 * `project_shared_chats`): the `project` section of the project's list. Partial: only chats that are shared, readable by
 * the project or have share rows, so the caller's private chats are not in it. A read uses it only when its filter
 * states one of those conditions (`projectSectionClause`).
 */
export const SHARED_PROJECT_CHATS_INDEX = {
  orgId: 1,
  projectId: 1,
  isDeleted: 1,
  lastActivityAt: -1,
  _id: -1,
} as const;

export type ListIndex =
  | typeof PROJECT_LIST_INDEX
  | typeof OWN_PROJECT_CHATS_INDEX
  | typeof SHARED_PROJECT_CHATS_INDEX;

/** The order every one of these indexes keeps: a list read in it stops after its page. */
export const PROJECT_LIST_ORDER = { lastActivityAt: -1, _id: -1 } as const;

/**
 * The index each read of one project's list goes through, so what it reads does not depend on the planner's choice.
 * `own`, page and count: the caller's own chats in the project, and no others. `project`: the project's chats that
 * others may read, newest first, so a page stops once it has its rows and never reads the caller's private chats.
 * `shared` has none here: it is read whole, as ids (`readSharedSection`).
 * The whole list (no section): a page through the project's chats newest first, as before there were sections (left to
 * choose, MongoDB may read the caller's every newer private chat). Its count is left to the planner: it reads the
 * caller's own chats through their index and the others through `project_shared_chats`, where the project's index
 * would test every chat of the project against the whole filter. A hint changes no row.
 */
export function projectSectionIndexes(
  section: ConversationListSection | undefined,
): { page: ListIndex; count?: ListIndex } {
  if (section === 'own')
    return { page: OWN_PROJECT_CHATS_INDEX, count: OWN_PROJECT_CHATS_INDEX };
  if (section === 'project')
    return {
      page: SHARED_PROJECT_CHATS_INDEX,
      count: SHARED_PROJECT_CHATS_INDEX,
    };
  return { page: PROJECT_LIST_INDEX };
}

type Clause = Record<string, unknown>;

/** What names a person in someone else's chat by the default rule: their share row, while the chat is shared. */
export const namedByShareRow = (userId: Types.ObjectId): Clause => ({
  isShared: true,
  sharedWith: { $elemMatch: { userId } },
});

/**
 * The shared section of a project's list, the chats with people that the caller is in, as alternatives that never meet:
 * their own chats shared with someone, and someone else's that names them (`named`).
 */
export function sharedSectionClauses(
  userId: Types.ObjectId,
  named: Clause = namedByShareRow(userId),
): Clause[] {
  return [
    { userId, isShared: true },
    { userId: { $ne: userId }, ...named },
  ];
}

/**
 * The project section: every other chat the list shows, which the project reads and the caller is in with nobody. A list
 * reaches someone else's chat only by a share row or through the project, so the three sections split it.
 */
export function projectSectionClause(
  userId: Types.ObjectId,
  named?: Clause,
): Clause {
  return {
    projectVisibility: 'project',
    $nor: sharedSectionClauses(userId, named),
  };
}

/** The caller's own section of a project's list: their chats with nobody else in them and not readable by the project. */
export function ownSectionClause(
  userId: Types.ObjectId,
): Record<string, unknown> {
  return {
    userId,
    isShared: { $ne: true },
    projectVisibility: { $ne: 'project' },
  };
}

/** MongoDB's refusal of a hint that names an index the collection does not have. */
const isMissingHintIndex = (error: unknown): boolean =>
  error instanceof Error &&
  error.message.includes(
    'hint provided does not correspond to an existing index',
  );

/** The indexes this process has said are missing: each once, not on every list. */
const missingIndexesLogged = new Set<string>();

/** MongoDB's default name of an index with these keys, as the warning names it. */
const nameOf = (index: ListIndex): string =>
  index === SHARED_PROJECT_CHATS_INDEX
    ? 'project_shared_chats'
    : Object.entries(index)
        .map(([key, order]) => `${key}_${String(order)}`)
        .join('_');

/** Forgets which missing indexes were reported: for tests that each need a process that has said nothing yet. */
export function forgetMissingIndexWarnings(): void {
  missingIndexesLogged.clear();
}

/**
 * `read` through `hint`, and once more without it when the collection does not have that index yet (a rolling deploy
 * before the index is built, or `MONGO_AUTO_INDEX=false` with its build pending): a slower list, never a failed one.
 * Says so once per index and process. Any other error is the read's own, and is thrown as is.
 */
export async function readWithHint<T>(
  hint: ListIndex | undefined,
  read: (options: { hint?: ListIndex }) => Promise<T>,
  ids: { orgId: string; projectId?: string },
): Promise<T> {
  if (hint === undefined) return read({});
  try {
    return await read({ hint });
  } catch (error) {
    if (!isMissingHintIndex(error)) throw error;
    const index = nameOf(hint);
    if (!missingIndexesLogged.has(index)) {
      missingIndexesLogged.add(index);
      logger.warn('A chat list index is not built yet: lists read without it', {
        index,
        org_id: ids.orgId,
        ...(ids.projectId !== undefined && { project_id: ids.projectId }),
      });
    }
    return read({});
  }
}
