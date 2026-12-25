import type { MemoryEraser } from '../../ports/memory-store';
import type { PartRegistry } from '../../ports/part-registry';
import { partitionKeyOf } from '../../domain/memory-parts';
import type { MemoryIndexMarks } from '../memory-index/memory-index-marks';

/**
 * A person's or an org's memory erasure that also takes the parts layer's rows: a person's contents (every holder of
 * their words) and everything of the org. An agent has no parts of its own: a holder's agent is a cached filter only.
 * With `marks`, the memory index is told too: a person's partition is reconciled whole (every point of it goes), and
 * the org's change sequences go with the org.
 */
export const withMemoryParts = (
  memories: MemoryEraser,
  parts: Pick<PartRegistry, 'eraseAuthor' | 'eraseOrg'>,
  marks?: Pick<MemoryIndexMarks, 'erased' | 'eraseOrg'>,
): MemoryEraser => ({
  async eraseUser(orgId, userId) {
    const erased =
      (await memories.eraseUser(orgId, userId)) +
      (await parts.eraseAuthor(orgId, userId));
    await marks?.erased(orgId, partitionKeyOf(userId));
    return erased;
  },
  async eraseOrg(orgId) {
    return (
      (await memories.eraseOrg(orgId)) +
      (await parts.eraseOrg(orgId)) +
      ((await marks?.eraseOrg(orgId)) ?? 0)
    );
  },
  eraseAgent: (orgId, agentKey) => memories.eraseAgent(orgId, agentKey),
});
