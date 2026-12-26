import type { MemoryEraser } from '../../ports/memory-store';
import type { PartRegistry } from '../../ports/part-registry';
import type { MemoryIndexMarks } from '../memory-index/memory-index-marks';

/**
 * A person's or an org's memory erasure that also takes the parts layer's rows: a person's contents (every holder of
 * their words) and everything of the org. An agent has no parts of its own: a holder's agent is a cached filter only.
 * The memory index is told of a person's erasure by the registry, in the same unit (`eraseAuthor` resets their
 * partition); with `marks`, the org's change sequences go with the org.
 */
export const withMemoryParts = (
  memories: MemoryEraser,
  parts: Pick<PartRegistry, 'eraseAuthor' | 'eraseOrg'>,
  marks?: Pick<MemoryIndexMarks, 'eraseOrg'>,
): MemoryEraser => ({
  async eraseUser(orgId, userId) {
    return (
      (await memories.eraseUser(orgId, userId)) +
      (await parts.eraseAuthor(orgId, userId))
    );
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
