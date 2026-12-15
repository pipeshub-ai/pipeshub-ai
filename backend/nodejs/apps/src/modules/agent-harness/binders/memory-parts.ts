import { hostname } from 'os';
import { randomUUID } from 'crypto';
import { activeOrgIds } from '../../../libs/repositories/agent-harness/active-orgs';
import { createLeaderLease } from '../../../libs/repositories/agent-harness/leader-lease';
import { createPartRegistry } from '../../../libs/repositories/agent-harness/memory-parts';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import { getOrgRepository } from '../../../libs/repositories/org';
import { silentHarnessLogger } from '../application/harness-log';
import { PartChangeConsumer } from '../application/memory-parts/part-change-consumer';
import { PartIngestion } from '../application/memory-parts/part-ingestion';
import { PartReconciler } from '../application/memory-parts/part-reconciler';
import { HarnessBinder } from './context';
import { AGENT_HARNESS_MEMORY_PARTS } from './tokens';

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
      const ingestion = new PartIngestion(conversations, registry);
      const log = logger ?? silentHarnessLogger;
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
        }),
      };
    })
    .inSingletonScope();
};
