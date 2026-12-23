import type { NextFunction, Response } from 'express';
import type { z } from 'zod';
import {
  BadRequestError,
  ServiceUnavailableError,
} from '../../../../../libs/errors/http.errors';
import type { AuthenticatedServiceRequest } from '../../../../../libs/middlewares/types';
import { getConversationRepository } from '../../../../../libs/repositories/conversation';
import { readableChatFilesSchema } from '../../../validators/es_validators';
import type { IConversationGuards } from '../http/conversation-guards';

type Asked = z.infer<typeof readableChatFilesSchema>['body'];

/** How many of the chats that hold one file are looked at, newest first, before the answer is "try again". */
export const CHATS_PER_FILE_MAX = 100;
const ASKED_AT_ONCE = 8;

/**
 * Of `files`, those the reader may open now through a chat: a live chat that holds the file for the file's owner
 * (`listOwnedChatsHolding`), and that the reader may open by the rule its own read routes apply. Where only the chat's
 * owner sends messages, that is a chat of the file's owner or one handed over from them; where others may send too, a
 * file they attach is theirs and counts in that chat. A message names its attachments as its sender sent them, so an id
 * someone else puts in a chat opens nothing.
 */
export async function filesReadableThroughChats(
  guards: Pick<IConversationGuards, 'readersAmong'>,
  orgId: string,
  { readerId, teamIds, files }: Asked,
): Promise<string[]> {
  const chats = await getConversationRepository().listOwnedChatsHolding(
    orgId,
    files,
  );
  const teams = new Map([[readerId, teamIds]]);
  const readable = new Set<string>();
  const looked = new Map<string, number>();
  const undecided = new Set<string>();
  for (let start = 0; start < chats.length; start += ASKED_AT_ONCE) {
    const opened = await Promise.all(
      chats
        .slice(start, start + ASKED_AT_ONCE)
        .map(async ({ sessionId, agentKey, recordIds }) => {
          const held = recordIds.filter((id) => {
            if (readable.has(id)) return false;
            const count = looked.get(id) ?? 0;
            if (count >= CHATS_PER_FILE_MAX) {
              undecided.add(id);
              return false;
            }
            looked.set(id, count + 1);
            return true;
          });
          if (held.length === 0) return [];
          const readers = await guards.readersAmong?.(
            { orgId, conversationId: sessionId, agentKey },
            [readerId],
            teams,
          );
          return readers?.includes(readerId) ? held : [];
        }),
    );
    opened.flat().forEach((id) => readable.add(id));
  }
  // A chat not looked at may be the one that opens the file, so "no" would be a guess.
  if ([...undecided].some((id) => !readable.has(id)))
    throw new ServiceUnavailableError(
      'PipesHub could not check who may open these files. Try again.',
    );
  return [...readable];
}

/**
 * The Python services ask it for a person who has been in a chat with someone else's file and wants the file. The org
 * is the token's, never the body's.
 */
export const readableChatFiles =
  (guards: Pick<IConversationGuards, 'readersAmong'>) =>
  async (
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const orgId: unknown = req.tokenPayload?.orgId;
      if (typeof orgId !== 'string' || orgId === '')
        throw new BadRequestError('Service token must carry orgId');
      const body = readableChatFilesSchema.shape.body.safeParse(req.body);
      if (!body.success) throw new BadRequestError('Invalid request payload');
      res.status(200).json({
        readable: await filesReadableThroughChats(guards, orgId, body.data),
      });
    } catch (error) {
      next(error);
    }
  };
