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
const QUESTIONS_PER_READ = 50;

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
  // Stored with this question, so the next follow-up finds the people too: from `filters` alone they are not stored.
  const appliedFilters: IAppliedFilters = {};
  for (const key of LISTS) {
    const list = stored[key]?.filter((node) => node.mentioned !== true);
    if (!chosen || list === undefined) continue;
    filters[key] = list.map((node) => node.id);
    appliedFilters[key] = list;
  }
  if (stored.people?.length) {
    filters.people = stored.people.map(({ roles, ids }) => ({ roles, ids }));
    appliedFilters.people = stored.people;
  }
  return {
    ...(Object.keys(filters).length > 0 && { filters, appliedFilters }),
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
    // To the start of the chat if need be: others may have asked since, and stopping early would search everything.
    for (let skip = 0; session; skip += QUESTIONS_PER_READ) {
      const rows = await repo.listMessages(sessionId, {
        orgId,
        order: 'desc',
        skip,
        limit: QUESTIONS_PER_READ,
        messageTypes: ['user_query'],
      });
      const last = rows
        .map(({ dto }) => dto)
        .find(
          (row) =>
            startsTurn(row as Parameters<typeof startsTurn>[0]) &&
            rowAuthorOf(row, idOf(session.session.userId)) === userId,
        );
      if (last?.appliedFilters) {
        // Dates sent with this question win over the stored ones.
        req.body = {
          ...body,
          ...requestScopeOf(last.appliedFilters),
          ...turnDatesOf(body),
        };
      }
      if (last || rows.length < QUESTIONS_PER_READ) break;
    }
    next();
  } catch (error: unknown) {
    next(error);
  }
}
