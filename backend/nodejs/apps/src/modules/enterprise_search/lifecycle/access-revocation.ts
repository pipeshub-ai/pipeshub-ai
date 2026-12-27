import { AIServiceCommand } from '../../../libs/commands/ai_service/ai.service.command';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import { TokenScopes } from '../../../libs/enums/token-scopes.enum';
import { AuthTokenService } from '../../../libs/services/authtoken.service';
import { Logger } from '../../../libs/services/logger.service';
import { forEnumeratedOrg } from '../../../libs/context/orgContext';
import { getConversationRepository } from '../../../libs/repositories/conversation';

const logger = Logger.getInstance({ service: 'conversation-lifecycle' });

const REVOKE_TIMEOUT_MS = 60_000;
const TOKEN_TTL = '5m';

export interface QueryServiceConfig {
  aiBackend: string;
  jwtSecret: string;
  scopedJwtSecret: string;
}

/** A deleted conversation whose sharees, project members or other viewers may still read its attachments and artifacts. */
export interface RevocationTarget {
  orgId: string;
  id: string;
  ownerId: string;
  sharedWithUserIds: readonly string[];
}

/**
 * Takes away the READER grants a conversation gave on its chat attachments and artifacts, through the query service's
 * permission routes, as the owner (they only touch records the owner holds). Besides the sharees it names, it asks for
 * every other holder of such a grant (`allReaders`): a project member or anyone else who viewed the chat got one too.
 * An attachment another conversation also carries (the owner's fork) loses them too: a READER edge does not say which
 * conversation gave it, so keeping them would leave this chat's sharees reading it for as long as the fork lives. The
 * owner keeps the OWNER edge (the query service removes READER grants only), and a viewer of a live conversation that
 * carries it gets READER back on the next page of it they load, as after an unshare. Unlike the share and unshare
 * syncs it reports failure, so the janitor can try again until it went through.
 */
export class ConversationAccessRevoker {
  constructor(private readonly config: () => QueryServiceConfig) {}

  /** True when nothing is left to revoke. */
  async revoke(target: RevocationTarget): Promise<boolean> {
    const userIds = [...new Set(target.sharedWithUserIds)].filter(
      (userId) => userId !== target.ownerId,
    );
    const recordIds = [
      ...new Set(
        (
          await getConversationRepository().listSessionAttachmentRefs(
            target.orgId,
            target.id,
          )
        ).map((ref) => ref.recordId),
      ),
    ];
    const attachments =
      recordIds.length === 0 ||
      (await this.call(target, 'attachments', {
        userIds,
        recordIds,
        allReaders: true,
      }));
    const artifacts = await this.call(target, 'artifacts', {
      conversationId: target.id,
      userIds,
      allReaders: true,
    });
    return attachments && artifacts;
  }

  private async call(
    target: RevocationTarget,
    records: 'attachments' | 'artifacts',
    body: Record<string, unknown>,
  ): Promise<boolean> {
    const config = this.config();
    try {
      const token = new AuthTokenService(
        config.jwtSecret,
        config.scopedJwtSecret,
      ).generateScopedToken(
        {
          userId: target.ownerId,
          orgId: target.orgId,
          scopes: [TokenScopes.CONVERSATION_PERMISSIONS],
        },
        TOKEN_TTL,
      );
      const response = await new AIServiceCommand({
        uri: `${config.aiBackend}/api/v1/chat/${records}/permissions`,
        method: HttpMethod.DELETE,
        headers: {
          Authorization: `Bearer ${token}`,
          'Content-Type': 'application/json',
        },
        body,
        timeoutMs: REVOKE_TIMEOUT_MS,
      }).execute();
      if (response.statusCode >= 200 && response.statusCode < 300) return true;
      logger.warn('Deleted conversation access not revoked', {
        conversationId: target.id,
        records,
        statusCode: response.statusCode,
      });
    } catch (error: unknown) {
      logger.warn('Deleted conversation access not revoked', {
        conversationId: target.id,
        records,
        errorType: error instanceof Error ? error.name : typeof error,
      });
    }
    return false;
  }
}

/**
 * Right after a delete: revokes the sharees' access and records it. A failure is only logged; the janitor's
 * `conversationPurge` finds the session again (its access is still owed) and retries.
 */
export async function revokeDeletedConversationAccess(
  config: QueryServiceConfig,
  session: {
    _id: unknown;
    orgId: unknown;
    userId: unknown;
    sharedWith?: ReadonlyArray<{ userId?: string | { toString(): string } }>;
  },
  now: () => number = Date.now,
): Promise<boolean> {
  const target: RevocationTarget = {
    orgId: String(session.orgId),
    id: String(session._id),
    ownerId: String(session.userId),
    sharedWithUserIds: (session.sharedWith ?? []).flatMap((share) =>
      share.userId ? [String(share.userId)] : [],
    ),
  };
  try {
    return await forEnumeratedOrg(
      target.orgId,
      'conversation-delete-revoke',
      async () => {
        if (!(await new ConversationAccessRevoker(() => config).revoke(target)))
          return false;
        await getConversationRepository().markAccessRevoked(
          target.orgId,
          target.id,
          now(),
        );
        return true;
      },
    );
  } catch (error: unknown) {
    logger.warn('Deleted conversation access not revoked', {
      conversationId: target.id,
      errorType: error instanceof Error ? error.name : typeof error,
    });
    return false;
  }
}
