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

/** Which of these uploads such a message names at all, whoever put them there. */
export type NamedElsewhere = (
  recordIds: readonly string[],
) => Promise<readonly string[]>;

/**
 * Leaves out the uploads another live conversation still carries (a fork of a shared chat): a delete never removes
 * what another live owner uses. That is read for each page right before it is erased, as another conversation can start
 * to carry an upload meanwhile. Asks for every other attachment once, in pages the query service's route takes
 * (QA15-F4). A page that fails throws: the conversation step is retried, and
 * the messages still name what is left. What a page reports gone is marked in
 * other conversations before the next page (QA-15G), and again on a rerun,
 * which reports it gone too. An aborted `signal` ends it before the next page.
 * `namedElsewhere` belongs with a `carriedElsewhere` that leaves out what
 * somebody else put there: `ownerId` is the message's sender, and only the
 * upload's record can confirm that the upload is theirs. Null where every
 * message counts.
 */
export async function eraseConversationAttachments(
  eraser: AttachmentEraser,
  orgId: string,
  attachments: readonly ConversationAttachment[],
  markRemoved: MarkAttachmentsRemoved,
  carriedElsewhere: CarriedElsewhere,
  namedElsewhere: NamedElsewhere | null,
  signal?: AbortSignal,
): Promise<AttachmentCounts> {
  const unique = [
    ...new Map(
      attachments.map((a) => [JSON.stringify([a.recordId, a.ownerId]), a]),
    ).values(),
  ];
  let erased = 0;
  let blobs = 0;
  let refused = 0;
  let unrecorded = 0;
  let marked = 0;
  for (let at = 0; at < unique.length; at += ATTACHMENT_ERASE_PAGE) {
    signal?.throwIfAborted();
    const asked = unique.slice(at, at + ATTACHMENT_ERASE_PAGE);
    // Asked for each owner: somebody else's note on the same record does not keep this one.
    const carried = new Map<string, Set<string>>();
    for (const ownerId of new Set(asked.map((a) => a.ownerId))) {
      const theirs = asked.filter((a) => a.ownerId === ownerId);
      const ids = theirs.map((a) => a.recordId);
      carried.set(ownerId, new Set(await carriedElsewhere(ids, ownerId)));
    }
    const unused = asked.filter(
      (a) => !carried.get(a.ownerId)?.has(a.recordId),
    );
    if (unused.length === 0) continue;
    const named = new Set(
      await namedElsewhere?.([...new Set(unused.map((a) => a.recordId))]),
    );
    const page = await eraser.eraseAttachments(
      orgId,
      unused.map((a) =>
        named.has(a.recordId) ? { ...a, onlyIfRecorded: true as const } : a,
      ),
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
