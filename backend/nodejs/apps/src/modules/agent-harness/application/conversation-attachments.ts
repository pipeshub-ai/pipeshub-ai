import { ATTACHMENT_ERASE_PAGE } from '../domain/session-erasure';
import {
  AttachmentEraser,
  ConversationAttachment,
  ConversationErasure,
} from '../ports/session-erasure';

type AttachmentCounts = Pick<
  ConversationErasure,
  | 'attachments'
  | 'attachmentBlobs'
  | 'attachmentsRefused'
  | 'attachmentsUnrecorded'
  | 'attachmentsMarkedRemoved'
>;

/**
 * Marks the org's messages outside the erased conversation that name one of
 * these uploads as removed; how many messages it marked.
 */
export type MarkAttachmentsRemoved = (
  recordIds: readonly string[],
) => Promise<number>;

/** Which of these uploads of `ownerId`'s a message of another live conversation of the org still carries. */
export type CarriedElsewhere = (
  recordIds: readonly string[],
  ownerId: string,
) => Promise<readonly string[]>;

/**
 * Leaves out the uploads another live conversation still carries (a fork of a shared chat): a delete never removes
 * what another live owner uses. Asks for every other attachment once, in pages the query service's route takes
 * (QA15-F4). A page that fails throws: the conversation step is retried, and
 * the messages still name what is left. What a page reports gone is marked in
 * other conversations before the next page (QA-15G), and again on a rerun,
 * which reports it gone too.
 */
export async function eraseConversationAttachments(
  eraser: AttachmentEraser,
  orgId: string,
  attachments: readonly ConversationAttachment[],
  markRemoved: MarkAttachmentsRemoved,
  carriedElsewhere: CarriedElsewhere,
): Promise<AttachmentCounts> {
  const byOwner = new Map<string, Set<string>>();
  for (const { recordId, ownerId } of attachments)
    byOwner.set(ownerId, (byOwner.get(ownerId) ?? new Set()).add(recordId));
  const unique: ConversationAttachment[] = [];
  for (const [ownerId, recordIds] of byOwner) {
    const kept = new Set(await carriedElsewhere([...recordIds], ownerId));
    for (const recordId of recordIds)
      if (!kept.has(recordId)) unique.push({ recordId, ownerId });
  }
  let erased = 0;
  let blobs = 0;
  let refused = 0;
  let unrecorded = 0;
  let marked = 0;
  for (let at = 0; at < unique.length; at += ATTACHMENT_ERASE_PAGE) {
    const page = await eraser.eraseAttachments(
      orgId,
      unique.slice(at, at + ATTACHMENT_ERASE_PAGE),
    );
    erased += page.attachments;
    blobs += page.blobs;
    refused += page.refused;
    unrecorded += page.unrecorded;
    if (page.removed.length > 0) marked += await markRemoved(page.removed);
  }
  return {
    attachments: erased,
    attachmentBlobs: blobs,
    ...(refused > 0 ? { attachmentsRefused: refused } : {}),
    ...(unrecorded > 0 ? { attachmentsUnrecorded: unrecorded } : {}),
    ...(marked > 0 ? { attachmentsMarkedRemoved: marked } : {}),
  };
}
