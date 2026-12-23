import type { NextFunction, Response } from 'express';
import type { z } from 'zod';
import { BadRequestError } from '../../../../../libs/errors/http.errors';
import type { AuthenticatedServiceRequest } from '../../../../../libs/middlewares/types';
import { getConversationRepository } from '../../../../../libs/repositories/conversation';
import { readableChatFilesSchema } from '../../../validators/es_validators';
import type { IConversationGuards } from '../http/conversation-guards';

type Asked = z.infer<typeof readableChatFilesSchema>['body'];
type AskedFile = Asked['files'][number];

/**
 * Of `files`, those the reader may open now through a chat: a chat of the file's owner, not deleted, that holds the file,
 * and that the reader may open by the rule its own read routes apply. Only the owner's chats count, because a message
 * names its attachments as its sender sent them: an id someone else puts in a chat of theirs opens nothing.
 */
export async function filesReadableThroughChats(
  guards: Pick<IConversationGuards, 'readersAmong'>,
  orgId: string,
  { readerId, teamIds, files }: Asked,
): Promise<string[]> {
  const byOwner = new Map<string, AskedFile[]>();
  for (const file of files)
    byOwner.set(file.ownerId, [...(byOwner.get(file.ownerId) ?? []), file]);
  const teams = new Map([[readerId, teamIds]]);
  const readable = new Set<string>();
  for (const [ownerId, owned] of byOwner) {
    const chats = await getConversationRepository().listOwnedChatsHolding(
      orgId,
      ownerId,
      {
        recordIds: owned.map((file) => file.recordId),
        sessionIds: owned.flatMap((file) => file.conversationId ?? []),
      },
    );
    for (const { sessionId, agentKey, recordIds } of chats) {
      const held = [
        ...recordIds,
        ...owned
          .filter((file) => file.conversationId === sessionId)
          .map((file) => file.recordId),
      ].filter((id) => !readable.has(id));
      if (held.length === 0) continue;
      const readers = await guards.readersAmong?.(
        { orgId, conversationId: sessionId, agentKey },
        [readerId],
        teams,
      );
      if (readers?.includes(readerId)) held.forEach((id) => readable.add(id));
    }
  }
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
