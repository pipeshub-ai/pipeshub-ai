import { handleBackendError } from '../../../libs/errors/backend-error';
import { InternalServerError } from '../../../libs/errors/http.errors';
import {
  markClientSafe,
  serverFailureMessage,
} from '../../../libs/errors/reader-friendly';
import { Logger } from '../../../libs/services/logger.service';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import { eraseConversationAttachments } from '../../agent-harness/application/conversation-attachments';
import { deleteConversationArtifactsOwnedBy } from '../../artifacts/services/conversation-artifacts.service';
import { AppConfig } from '../../tokens_manager/config/config';
import { ATTACHMENT_ERASE_PAGE } from '../../agent-harness/domain/session-erasure';
import {
  ArtifactErasureFailedError,
  HarnessArtifactEraser,
} from '../adapters/harness-artifact-eraser';

const logger = Logger.getInstance({ service: 'Temporary Chat Cleanup' });
// The query service's erase route refuses a whole page for a longer id. A message may name one, but no upload has it.
const MAX_UPLOAD_ID_LENGTH = 128;

/**
 * Erases the uploads this temporary chat's messages carry, the way a deleted chat's erasure does: as the chat's org and
 * owner, leaving what another live chat carries. The person's own delete of an upload cannot serve here: it refuses
 * one a stored message carries, and the messages must outlive the files so that a retry still finds them. Throws when
 * the files could not be erased. A file the query service refuses (not this owner's upload) stays and is no failure. An
 * aborted `signal` ends it before the next page, also with a throw; what is left is found again. `alreadySent` collects
 * the kept uploads marked as sent, and those in it are not asked for again: an interrupted caller passes it once more.
 */
export async function deleteTemporaryChatAttachments(
  appConfig: AppConfig,
  conversationId: string,
  owner: { orgId: string; userId: string },
  signal?: AbortSignal,
  alreadySent = new Set<string>(),
): Promise<void> {
  const repo = getConversationRepository();
  const refs = (
    await repo.listSessionAttachmentRefs(owner.orgId, conversationId)
  ).filter(({ recordId }) => recordId.length <= MAX_UPLOAD_ID_LENGTH);
  if (refs.length === 0) return;
  const eraser = new HarnessArtifactEraser(() => appConfig);
  let kept: string[] = [];
  try {
    const erased = await eraseConversationAttachments(
      eraser,
      owner.orgId,
      refs.map(({ recordId }) => ({ recordId, ownerId: owner.userId })),
      (ids) => repo.markAttachmentsRemoved(owner.orgId, conversationId, ids),
      async (ids) => {
        kept = await repo.listCarriedAttachments(
          owner.orgId,
          ids,
          conversationId,
          { liveOnly: true },
        );
        return kept;
      },
      signal,
    );
    // An upload still marked as waiting for a message would go with the conversation's unsent uploads.
    const unmarked = kept.filter((id) => !alreadySent.has(id));
    for (let at = 0; at < unmarked.length; at += ATTACHMENT_ERASE_PAGE) {
      signal?.throwIfAborted();
      const page = unmarked.slice(at, at + ATTACHMENT_ERASE_PAGE);
      await eraser.markSent(owner.orgId, conversationId, page);
      page.forEach((id) => alreadySent.add(id));
    }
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
    // Passed on, a 404 (no such route there) would read as the purge's own: the chat is gone.
    if (
      error instanceof ArtifactErasureFailedError &&
      error.statusCode === 404
    ) {
      throw markClientSafe(
        new InternalServerError(
          serverFailureMessage('delete the files of this chat'),
        ),
      );
    }
    throw handleBackendError(error, 'delete the files of this chat', {
      credential: 'service',
    });
  }
}

/**
 * Chat attachments, then artifacts. Throws when either could not be deleted, so the caller keeps the chat for a retry.
 * For the owner's own close: the artifact delete acts as them. The expiry sweep, which has no caller, erases with the
 * org's service tokens instead.
 */
export async function purgeTemporaryChatSideEffects(
  appConfig: AppConfig,
  conversationId: string,
  owner: { authorization: string; orgId: string; userId: string },
): Promise<void> {
  await deleteTemporaryChatAttachments(appConfig, conversationId, owner);
  await deleteConversationArtifactsOwnedBy(appConfig, conversationId, owner);
}
