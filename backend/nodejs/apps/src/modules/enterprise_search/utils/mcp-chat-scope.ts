import { NextFunction, Response } from 'express';
import { getCurrentOrgId } from '../../../libs/context/orgContext';
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import { turnDatesOf } from '../../../libs/validators/turn-dates';
import { mcpSurface } from '../../agent-harness/transport/chat-turn-route';
import { idOf, rowAuthorOf } from '../services/conversation/privacy/visibility';
import type { IAppliedFilters } from '../types/conversation.interfaces';
import { startsTurn } from './viewer-redaction';

const APP_LISTS = ['apps', 'kb'] as const;
const BELOW_APP_LISTS = ['recordGroups', 'records', 'recordsExact'] as const;
const LISTS = [...APP_LISTS, ...BELOW_APP_LISTS];
/** How far back the caller's own question is looked for. */
const QUESTIONS_READ = 50;

/** The request fields that ask with a stored question's sources, people and dates again, as the page does on reopening. */
export const requestScopeOf = (
  stored: IAppliedFilters,
): Record<string, unknown> => {
  const nodes = LISTS.flatMap((key) => stored[key] ?? []);
  // Sources named with @ were for that question alone.
  const kept = nodes.filter((node) => node.mentioned !== true);
  // Empty lists beside named sources, or on a row from before a missing list was kept absent, are no choice of none.
  const chosen =
    kept.length > 0 ||
    (nodes.length === 0 && !BELOW_APP_LISTS.some((key) => stored[key] != null));
  const filters: Record<string, unknown> = {};
  for (const key of LISTS) {
    const list = stored[key];
    if (!chosen || list == null) continue;
    filters[key] = list
      .filter((node) => node.mentioned !== true)
      .map((node) => node.id);
  }
  if (stored.people?.length) {
    filters.people = stored.people.map(({ roles, ids }) => ({ roles, ids }));
  }
  return {
    ...(Object.keys(filters).length > 0 && { filters }),
    ...turnDatesOf(stored),
  };
};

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
    const rows = session
      ? await repo.listMessages(sessionId, {
          orgId,
          order: 'desc',
          limit: QUESTIONS_READ,
          messageTypes: ['user_query'],
        })
      : [];
    const last = rows
      .map(({ dto }) => dto)
      .find(
        (row) =>
          startsTurn(row as Parameters<typeof startsTurn>[0]) &&
          rowAuthorOf(row, idOf(session?.session.userId)) === userId,
      );
    if (last?.appliedFilters) {
      Object.assign(body, requestScopeOf(last.appliedFilters));
    }
    next();
  } catch (error: unknown) {
    next(error);
  }
}
