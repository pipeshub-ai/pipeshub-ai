import { hostname } from 'os';
import { randomUUID } from 'crypto';
import { activeOrgIds } from '../../../libs/repositories/agent-harness/active-orgs';
import { createLeaderLease } from '../../../libs/repositories/agent-harness/leader-lease';
import { createPartRegistry } from '../../../libs/repositories/agent-harness/memory-parts';
import { createMemoryIndexFeed } from '../../../libs/repositories/agent-harness/memory-index-feed';
import { getOutboxRepository } from '../../../libs/repositories/outbox';
import { MemoryIndexAuthority } from '../application/memory-index/memory-index-authority';
import { MemoryIndexMarks } from '../application/memory-index/memory-index-marks';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import { getOrgRepository } from '../../../libs/repositories/org';
import { getOrgEraseRepository } from '../../../libs/repositories/org-erase';
import { getUserRepository } from '../../../libs/repositories/user';
import type { UserRepository } from '../../../libs/repositories/user/types';
import type { PartRegistry } from '../ports/part-registry';
import type { MemoryIndexFeed } from '../ports/memory-index-feed';
import { silentHarnessLogger } from '../application/harness-log';
import { PartChangeConsumer } from '../application/memory-parts/part-change-consumer';
import { PartIngestion } from '../application/memory-parts/part-ingestion';
import { PartReconciler } from '../application/memory-parts/part-reconciler';
import { ChatNodeReconciler } from '../application/memory-parts/chat-node-reconciler';
import { chatMemoryAllowance } from '../application/chat-records';
import { HarnessBinder, memorySettingsOf } from './context';
import { AGENT_HARNESS_MEMORY_PARTS } from './tokens';

/**
 * Of these authors, the deleted people: a person id the user store no longer has live. An id that names no person (not
 * an object id) is never erased. A failed read throws, so a sync fails and is tried again rather than erase.
 */
export const erasedAuthorsVia =
  (users: () => Pick<UserRepository, 'listLiveByIds'>) =>
  async (
    orgId: string,
    authorIds: readonly string[],
  ): Promise<ReadonlySet<string>> => {
    const people = authorIds.filter((id) => /^[0-9a-f]{24}$/i.test(id));
    if (people.length === 0) return new Set();
    const live = new Set(
      (await users().listLiveByIds(orgId, people)).map((u) => u._id),
    );
    return new Set(people.filter((id) => !live.has(id)));
  };

/** The memory index's marks over the deployment's feed and outbox (MEM-V2 V1.3). */
export const createMemoryIndexMarks = (): MemoryIndexMarks =>
  new MemoryIndexMarks(createMemoryIndexFeed(), getOutboxRepository());

/**
 * The parts layer's background work (the change consumer and the hourly reconciler, started with the harness) and the
 * memory index's authority, read by the projector through the worker-only routes.
 */
export interface MemoryPartServices {
  consumer: PartChangeConsumer;
  reconciler: PartReconciler;
  index: MemoryIndexAuthority;
  /** The registry and feed the index reads, for the pre-run packet's gate (memory v2 B1). */
  registry: PartRegistry;
  feed: MemoryIndexFeed;
}

export const bindMemoryParts: HarnessBinder = ({
  container,
  dependencies,
  logger,
}) => {
  const parts = dependencies.memoryParts;
  if (parts === undefined || container.isBound(AGENT_HARNESS_MEMORY_PARTS))
    return;
  container
    .bind<MemoryPartServices>(AGENT_HARNESS_MEMORY_PARTS)
    .toDynamicValue(() => {
      const feed = createMemoryIndexFeed();
      // Every write of the registry marks what it changed in its own unit.
      const registry = createPartRegistry(
        new MemoryIndexMarks(feed, getOutboxRepository()),
      );
      const conversations = getConversationRepository();
      const erasedAuthors = erasedAuthorsVia(getUserRepository);
      const orgDeleted = async (orgId: string): Promise<boolean> =>
        !(await getOrgRepository().isActive(orgId));
      const ingestion = new PartIngestion(
        conversations,
        registry,
        erasedAuthors,
      );
      const log = logger ?? silentHarnessLogger;
      const chatNodes =
        parts.chatNodes === undefined
          ? undefined
          : new ChatNodeReconciler({
              conversations,
              // The org's policy as the edition binds it (unbound: personal memory for every org), and the owner's switch.
              allowance: chatMemoryAllowance(
                memorySettingsOf(container),
                dependencies.memory?.choices,
              ),
              nodes: parts.chatNodes,
            });
      return {
        consumer: new PartChangeConsumer(
          ingestion,
          parts.consumer,
          log,
          parts.concurrency,
          undefined,
          undefined,
          () => registry.ping(),
          chatNodes,
        ),
        reconciler: new PartReconciler({
          ingestion,
          registry,
          conversations,
          orgs: activeOrgIds,
          orgDeleted,
          lease: createLeaderLease(),
          holderId: `${hostname()}:${String(process.pid)}:${randomUUID()}`,
          logger: log,
          ...(chatNodes !== undefined ? { chatNodes } : {}),
        }),
        index: new MemoryIndexAuthority({
          registry,
          conversations,
          feed,
          erasedAuthors,
          orgDeleted,
          deletedOrgs: async () =>
            (await getOrgEraseRepository()?.listDeleted()) ?? [],
        }),
        registry,
        feed,
      };
    })
    .inSingletonScope();
};
