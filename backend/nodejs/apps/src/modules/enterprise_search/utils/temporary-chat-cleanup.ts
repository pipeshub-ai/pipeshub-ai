import { handleBackendError } from '../../../libs/errors/backend-error';
import { AuthTokenService } from '../../../libs/services/authtoken.service';
import { Logger } from '../../../libs/services/logger.service';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import { eraseConversationAttachments } from '../../agent-harness/application/conversation-attachments';
import { deleteConversationArtifactsOwnedBy } from '../../artifacts/services/conversation-artifacts.service';
import { AppConfig } from '../../tokens_manager/config/config';
import { HarnessArtifactEraser } from '../adapters/harness-artifact-eraser';

const logger = Logger.getInstance({ service: 'Temporary Chat Cleanup' });
const STAND_IN_TTL_SECONDS = 60;
// The query service's erase route refuses a whole page for a longer id. A message may name one, but no upload has it.
const MAX_UPLOAD_ID_LENGTH = 128;

/**
 * Erases the uploads this temporary chat's messages carry, the way a deleted chat's erasure does: as the chat's org and
 * owner, leaving what another live chat carries. The person's own delete of an upload cannot serve here: it refuses
 * one a stored message carries, and the messages must outlive the files so that a retry still finds them. Throws when
 * the files could not be erased. A file the query service refuses (not this owner's upload) stays and is no failure.
 */
export async function deleteTemporaryChatAttachments(
  appConfig: AppConfig,
  conversationId: string,
  owner: { orgId: string; userId: string },
): Promise<void> {
  const repo = getConversationRepository();
  const refs = (
    await repo.listSessionAttachmentRefs(owner.orgId, conversationId)
  ).filter(({ recordId }) => recordId.length <= MAX_UPLOAD_ID_LENGTH);
  if (refs.length === 0) return;
  try {
    const erased = await eraseConversationAttachments(
      new HarnessArtifactEraser(() => appConfig),
      owner.orgId,
      refs.map(({ recordId }) => ({ recordId, ownerId: owner.userId })),
      (ids) => repo.markAttachmentsRemoved(owner.orgId, conversationId, ids),
      (ids) =>
        repo.listCarriedAttachments(owner.orgId, ids, conversationId, {
          liveOnly: true,
        }),
    );
    if (erased.attachmentsRefused !== undefined) {
      logger.warn(
        'Temporary chat attachments kept: not uploaded by its owner',
        {
          conversationId,
          refused: erased.attachmentsRefused,
        },
      );
    }
  } catch (error: unknown) {
    throw handleBackendError(error, 'delete the files of this chat', {
      credential: 'service',
    });
  }
}

export function mintTemporaryChatCleanupAuthorization(
  appConfig: AppConfig,
  owner: { orgId: string; userId: string },
): string {
  const token = new AuthTokenService(
    appConfig.jwtSecret,
    appConfig.scopedJwtSecret,
  ).generateToken(
    {
      userId: owner.userId,
      orgId: owner.orgId,
      role: 'member',
    },
    STAND_IN_TTL_SECONDS,
  );
  return `Bearer ${token}`;
}

/**
 * Chat attachments, then artifacts. Throws when either could not be deleted, so the caller keeps the chat for a retry.
 * Attachments go first: they need only the org's service token, while the artifact delete acts as the owner and is
 * refused once their account is removed.
 */
export async function purgeTemporaryChatSideEffects(
  appConfig: AppConfig,
  conversationId: string,
  owner: { authorization: string; orgId: string; userId: string },
): Promise<void> {
  await deleteTemporaryChatAttachments(appConfig, conversationId, owner);
  await deleteConversationArtifactsOwnedBy(appConfig, conversationId, owner);
}
