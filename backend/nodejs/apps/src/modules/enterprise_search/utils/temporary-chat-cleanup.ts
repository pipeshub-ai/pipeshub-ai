import { handleBackendError } from '../../../libs/errors/backend-error';
import { InternalServerError } from '../../../libs/errors/http.errors';
import {
  markClientSafe,
  serverFailureMessage,
} from '../../../libs/errors/reader-friendly';
import { forEnumeratedOrg } from '../../../libs/context/orgContext';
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

/** The uploads of one chat that a cleanup is finished with: erased, or kept and marked as sent. */
export interface CleanupProgress {
  readonly removed: Set<string>;
  readonly sent: Set<string>;
}
export const newCleanupProgress = (): CleanupProgress => ({
  removed: new Set(),
  sent: new Set(),
});

/**
 * Erases the uploads the messages of a temporary or deleted chat carry, the way a deleted chat's erasure does: as the chat's org and
 * owner, leaving what another live chat carries. The person's own delete of an upload cannot serve here: it refuses
 * one a stored message carries, and the messages must outlive the files so that a retry still finds them. Throws when
 * the files could not be erased. A file the query service refuses (not this owner's upload) stays and is no failure. An
 * aborted `signal` ends it before the next page, also with a throw; what is left is found again. `done` collects
 * the uploads finished with, and those are not asked for again: an interrupted caller passes it once more.
 */
export async function deleteChatAttachments(
  appConfig: AppConfig,
  conversationId: string,
  owner: { orgId: string; userId: string },
  signal?: AbortSignal,
  done = newCleanupProgress(),
): Promise<void> {
  const repo = getConversationRepository();
  const refs = (
    await repo.listSessionAttachmentRefs(owner.orgId, conversationId)
  ).filter(
    ({ recordId }) =>
      recordId.length <= MAX_UPLOAD_ID_LENGTH && !done.removed.has(recordId),
  );
  if (refs.length === 0) return;
  const eraser = new HarnessArtifactEraser(() => appConfig);
  const kept: string[] = [];
  try {
    const erased = await eraseConversationAttachments(
      eraser,
      owner.orgId,
      refs.map(({ recordId }) => ({ recordId, ownerId: owner.userId })),
      async (ids) => {
        const count = await repo.markAttachmentsRemoved(
          owner.orgId,
          conversationId,
          ids,
        );
        // Only now: until the other messages say so too, a retry has to be told of these again.
        ids.forEach((id) => done.removed.add(id));
        return count;
      },
      async (ids) => {
        const carried = await repo.listCarriedAttachments(
          owner.orgId,
          ids,
          conversationId,
          { liveOnly: true },
        );
        kept.push(...carried);
        return carried;
      },
      null,
      signal,
    );
    // An upload still marked as waiting for a message would go with the conversation's unsent uploads.
    const unmarked = kept.filter((id) => !done.sent.has(id));
    for (let at = 0; at < unmarked.length; at += ATTACHMENT_ERASE_PAGE) {
      signal?.throwIfAborted();
      const page = unmarked.slice(at, at + ATTACHMENT_ERASE_PAGE);
      await eraser.markSent(owner.orgId, conversationId, page);
      page.forEach((id) => done.sent.add(id));
    }
    if (erased.attachmentsRefused !== undefined) {
      logger.warn('Chat attachments kept: not uploaded by its owner', {
        conversationId,
        refused: erased.attachmentsRefused,
      });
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
 * After the delete of a chat that no erasure job takes: its files go with it, but for those another live chat carries.
 * A failure is only logged, as the chat is gone already: the `chatAbandonedUploads` sweep finds what is left, and what
 * somebody else than the owner uploaded into the chat.
 */
export async function deleteDeletedChatAttachments(
  appConfig: AppConfig,
  chat: { _id: unknown; orgId: unknown; userId: unknown },
): Promise<void> {
  const conversationId = String(chat._id);
  const owner = { orgId: String(chat.orgId), userId: String(chat.userId) };
  try {
    await forEnumeratedOrg(owner.orgId, 'conversation-delete-attachments', () =>
      deleteChatAttachments(appConfig, conversationId, owner),
    );
  } catch (error: unknown) {
    logger.warn('Deleted chat attachments not erased; left to the sweep', {
      conversationId,
      errorType: error instanceof Error ? error.name : typeof error,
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
  await deleteChatAttachments(appConfig, conversationId, owner);
  await deleteConversationArtifactsOwnedBy(appConfig, conversationId, owner);
}
