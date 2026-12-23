import type {
  AccessLevel,
  ConversationRepository,
  SessionShareDto,
} from '../../../../src/libs/repositories/conversation';

/** Changes who a conversation is shared with as the share routes do, wherever the repository keeps its shares. */
const change = async (
  repo: ConversationRepository,
  sessionId: string,
  next: (shares: SessionShareDto[]) => SessionShareDto[],
): Promise<void> => {
  const session = await repo.findById(sessionId);
  if (session === null) throw new Error(`no conversation ${sessionId}`);
  const sharedWith = next(session.sharedWith ?? []);
  const scope =
    session.sessionType === 'agent'
      ? {
          kind: 'agent' as const,
          ...(session.agentKey != null ? { agentKey: session.agentKey } : {}),
        }
      : { kind: 'chat' as const };
  const written = await repo.setSharing(scope, sessionId, {
    isShared: sharedWith.length > 0,
    sharedWith,
  });
  if (written === null)
    throw new Error(`the shares of ${sessionId} were not written`);
};

export const withShare = (
  repo: ConversationRepository,
  sessionId: string,
  userId: string,
  accessLevel: AccessLevel,
): Promise<void> =>
  change(repo, sessionId, (shares) => [...shares, { userId, accessLevel }]);

export const withoutShare = (
  repo: ConversationRepository,
  sessionId: string,
  userId: string,
): Promise<void> =>
  change(repo, sessionId, (shares) =>
    shares.filter((share) => share.userId !== userId),
  );
