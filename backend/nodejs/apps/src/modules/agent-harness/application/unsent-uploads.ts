import { ATTACHMENT_ERASE_PAGE } from '../domain/session-erasure';
import type {
  AttachmentCarriers,
  AttachmentEraser,
  UnsentAttachments,
} from '../ports/session-erasure';

/** The uploads still marked as waiting for a message, the messages that carry them, and what erases the rest. */
export interface UnsentUploads {
  uploads: UnsentAttachments;
  carriers: AttachmentCarriers;
  eraser: AttachmentEraser;
}

/**
 * One page of an org's waiting uploads made before `before`, or of `ownerId`'s
 * among them: one a message carries is marked sent and kept, one none carries
 * is erased. The mark alone never decides, since a message can be written
 * without it. Throws, with nothing of the page erased, when the messages can't
 * be read. `next` is null after the last page.
 */
export async function eraseUnsentPage(
  deps: UnsentUploads,
  orgId: string,
  before: number,
  after: string | null,
  ownerId?: string,
): Promise<{ erased: number; next: string | null }> {
  const page = await deps.uploads.unsent(
    orgId,
    before,
    ATTACHMENT_ERASE_PAGE,
    after,
  );
  const uploads =
    ownerId === undefined
      ? page.uploads
      : page.uploads.filter((upload) => upload.ownerId === ownerId);
  const next = page.remaining ? page.next : null;
  if (uploads.length === 0) return { erased: 0, next };

  const carried = await deps.carriers.carriedBy(
    orgId,
    uploads.map((upload) => upload.recordId),
    new Map(uploads.map((upload) => [upload.recordId, upload.ownerId])),
  );
  const byConversation = new Map<string, string[]>();
  for (const [recordId, conversationId] of carried) {
    byConversation.set(conversationId, [
      ...(byConversation.get(conversationId) ?? []),
      recordId,
    ]);
  }
  for (const [conversationId, recordIds] of byConversation) {
    await deps.uploads.markSent(orgId, conversationId, recordIds);
  }

  const abandoned = uploads.filter((upload) => !carried.has(upload.recordId));
  if (abandoned.length === 0) return { erased: 0, next };
  const { attachments } = await deps.eraser.eraseAttachments(
    orgId,
    abandoned.map((upload) => ({
      recordId: upload.recordId,
      ownerId: upload.ownerId,
    })),
  );
  return { erased: attachments, next };
}
