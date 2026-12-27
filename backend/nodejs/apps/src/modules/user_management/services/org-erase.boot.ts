/**
 * Installs what deletes and erases organisations need once the services they reach exist: the hooks (this build's
 * defaults, unless the edition installed its own first), the delete-time deactivation and the eraser the org purge
 * task runs.
 */
import type { Logger } from '../../../libs/services/logger.service';
import type { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import type { AppConfig } from '../../tokens_manager/config/config';
import type { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { envSeconds } from '../../../libs/janitor/data-retention';
import { getOrgEraseRepository } from '../../../libs/repositories/org-erase';
import {
  defaultOrgEraseHooks,
  installOrgEraseHooks,
  orgEraseHooks,
  orgEraseHooksInstalled,
} from '../../../libs/services/org-erase/hooks';
import {
  OrgEraser,
  type RedisKeys,
} from '../../../libs/services/org-erase/org-eraser';
import { NoRedisProvider } from '../../../libs/services/redis/noRedisProvider';
import { getRedisProvider } from '../../../libs/services/redis/connectionProviderFactory';
import { redisConnectionConfigFromHostPort } from '../../../libs/services/redis/connectionConfig';
// From config: the container this build's app initialises.
import { StorageContainer } from '../../../config';
import type { StorageController } from '../../storage/controllers/storage.controller';
import type { CrawlingSchedulerService } from '../../crawling_manager/services/crawling_service';
import { installOrgEraser } from '../janitor/org-purge.task';
import type { EntitiesEventProducer, EventType } from './entity_events.service';
import {
  installOrgLifecycleService,
  OrgLifecycleService,
} from './org-lifecycle.service';

/**
 * Every stored file of the organisation: `<orgId>/` in the storage the settings of `storageOrgId` (by default the
 * organisation's own) resolve to. Answers how many files are left: 0, or 1 when any is.
 */
export async function deleteOrgFilesFromStorage(
  orgId: string,
  storageOrgId: string = orgId,
): Promise<number> {
  const adapter = await StorageContainer.getInstance()
    .get<StorageController>('StorageController')
    .initializeStorageAdapter({
      user: { orgId: storageOrgId },
    } as unknown as AuthenticatedUserRequest);
  // The trailing slash keeps org `a1` from matching `a10`.
  const deleted = await adapter.deleteTree(`${orgId}/`);
  if (deleted.statusCode >= 300)
    throw new Error(
      `files of org ${orgId} not deleted (status ${deleted.statusCode})`,
    );
  return (await adapter.listObjects(`${orgId}/`, { limit: 1 })).objects.length;
}

function redisKeys(appConfig: AppConfig): RedisKeys | null {
  const provider = getRedisProvider(
    redisConnectionConfigFromHostPort(appConfig.redis),
  );
  if (provider instanceof NoRedisProvider) return null;
  return {
    scan: (pattern) => provider.scanKeys(pattern),
    del: async (key) => {
      await provider.getClient().del(key);
    },
  };
}

export function installOrgErase(deps: {
  logger: Logger;
  appConfig: AppConfig;
  /** Resolved on use: the services may be bound after this runs. */
  scheduler: () => CrawlingSchedulerService;
  events: () => EntitiesEventProducer;
  kv: KeyValueStoreService;
}): void {
  if (!orgEraseHooksInstalled())
    installOrgEraseHooks(defaultOrgEraseHooks(deleteOrgFilesFromStorage));
  installOrgLifecycleService(
    new OrgLifecycleService({
      removeSchedules: (orgId) => deps.scheduler().removeAllJobs(orgId),
      hooks: orgEraseHooks,
      logger: deps.logger,
    }),
  );
  const repo = getOrgEraseRepository();
  let redis: RedisKeys | null | undefined;
  const waitSeconds = envSeconds('ORG_PURGE_RESULT_WAIT_SECONDS');
  installOrgEraser(
    repo
      ? new OrgEraser({
          repo,
          kv: deps.kv,
          redis: () =>
            redis === undefined ? (redis = redisKeys(deps.appConfig)) : redis,
          publish: async (eventType, payload) => {
            await deps.events().publishEvent({
              // eslint-disable-next-line @typescript-eslint/no-unsafe-enum-assignment -- the eraser publishes EventType names
              eventType: eventType as EventType,
              timestamp: Date.now(),
              payload: payload as never,
            });
          },
          hooks: orgEraseHooks,
          logger: deps.logger,
          ...(waitSeconds !== null && { resultWaitMs: waitSeconds * 1000 }),
        })
      : null,
  );
}
