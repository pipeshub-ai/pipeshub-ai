import { getConversationRepository } from '../../conversation';
import { AttachmentCarriers } from '../../../../modules/agent-harness/ports/session-erasure';
import { Org } from '../../../../modules/user_management/schema/org.schema';

/**
 * The messages that carry chat attachments (CLEANUP-G5), through the conversation repository. An attachment another
 * conversation's erasure marked removed still counts as carried: that message names it.
 */
export class HarnessAttachmentCarriers implements AttachmentCarriers {
  async orgs(): Promise<string[]> {
    const orgs = await Org.find({ isDeleted: { $ne: true } }, { _id: 1 })
      .read('primary')
      .lean();
    return orgs.map((org) => String(org._id));
  }

  carriedBy(
    orgId: string,
    recordIds: readonly string[],
    ownerOf?: ReadonlyMap<string, string>,
  ): Promise<Map<string, string>> {
    return getConversationRepository().findAttachmentCarriers(
      orgId,
      recordIds,
      ownerOf,
    );
  }
}
