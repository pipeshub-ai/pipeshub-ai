import { hostname } from 'os';
import { randomUUID } from 'crypto';
import { activeOrgIds } from '../../../libs/repositories/agent-harness/active-orgs';
import { createLeaderLease } from '../../../libs/repositories/agent-harness/leader-lease';
import { createPartRegistry } from '../../../libs/repositories/agent-harness/memory-parts';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import { getOrgRepository } from '../../../libs/repositories/org';
import { getUserRepository } from '../../../libs/repositories/user';
import type { UserRepository } from '../../../libs/repositories/user/types';
import { silentHarnessLogger } from '../application/harness-log';
import { PartChangeConsumer } from '../application/memory-parts/part-change-consumer';
import { PartIngestion } from '../application/memory-parts/part-ingestion';
import { PartReconciler } from '../application/memory-parts/part-reconciler';
import { ChatNodeReconciler } from '../application/memory-parts/chat-node-reconciler';
import { chatMemoryAllowance } from '../application/chat-records';
import { PERSONAL_MEMORY } from '../domain/memory';
import {
  AGENT_HARNESS_MEMORY_SETTINGS,
  type MemorySettings,
} from '../ports/memory-store';
import { boundOrNull, HarnessBinder } from './context';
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

/** The parts layer's background work: the change consumer and the hourly reconciler. Started with the harness. */
export interface MemoryPartServices {
  consumer: PartChangeConsumer;
  reconciler: PartReconciler;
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
      const registry = createPartRegistry();
      const conversations = getConversationRepository();
      const ingestion = new PartIngestion(
        conversations,
        registry,
        erasedAuthorsVia(getUserRepository),
      );
      const log = logger ?? silentHarnessLogger;
      const chatNodes =
        parts.chatNodes === undefined
          ? undefined
          : new ChatNodeReconciler({
              conversations,
              // The org's policy as the edition binds it (unbound: personal memory for every org), and the owner's switch.
              allowance: chatMemoryAllowance(
                boundOrNull<MemorySettings>(
                  container,
                  AGENT_HARNESS_MEMORY_SETTINGS,
                ) ?? { read: () => Promise.resolve(PERSONAL_MEMORY) },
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
        ),
        reconciler: new PartReconciler({
          ingestion,
          registry,
          conversations,
          orgs: activeOrgIds,
          orgDeleted: async (orgId) =>
            !(await getOrgRepository().isActive(orgId)),
          lease: createLeaderLease(),
          holderId: `${hostname()}:${String(process.pid)}:${randomUUID()}`,
          logger: log,
          ...(chatNodes !== undefined ? { chatNodes } : {}),
        }),
      };
    })
    .inSingletonScope();
};
