import type { JanitorTask } from '../../../libs/services/janitor/types';
import type { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { configPaths } from '../../configuration_manager/paths/paths';
import type { AppConfig } from '../../tokens_manager/config/config';
import {
  ChatLifecycleConfig,
  createConversationPurgeTask,
  createDeletedAtBackfillTask,
  createLegacyConversationDropTask,
  defaultPurgeSteps,
} from './janitor-tasks';
import { createChatRetentionTask } from './chat-retention-task';
import { createInterruptedChatsTask } from './interrupted-chats-task';
import { createTemporaryChatSweepTask } from './temporary-chat-task';

/** Which legacy collections the chat sessions migration finished copying; a read that fails throws (nothing is dropped). */
export async function legacyCopiesMigrated(
  kv: Pick<KeyValueStoreService, 'get'>,
): Promise<{ chat: boolean; agent: boolean }> {
  const raw = await kv.get<string>(configPaths.chatSessionsMigration);
  const flag = (raw ? JSON.parse(raw) : {}) as Record<string, unknown>;
  return {
    chat: flag.conversationsMigrated === true,
    agent: flag.agentConversationsMigrated === true,
  };
}

/** The chat lifecycle's janitor tasks. */
export function createChatJanitorTasks(deps: {
  appConfig: AppConfig;
  kv: Pick<KeyValueStoreService, 'get'>;
}): JanitorTask[] {
  const config = (): ChatLifecycleConfig => ({
    aiBackend: deps.appConfig.aiBackend,
    jwtSecret: deps.appConfig.jwtSecret,
    scopedJwtSecret: deps.appConfig.scopedJwtSecret,
    storageEndpoint: deps.appConfig.storage.endpoint,
  });
  const steps = defaultPurgeSteps(config);
  return [
    createConversationPurgeTask(steps),
    createDeletedAtBackfillTask(),
    createLegacyConversationDropTask(() => legacyCopiesMigrated(deps.kv)),
    createTemporaryChatSweepTask(deps.appConfig, steps),
    createChatRetentionTask(),
    createInterruptedChatsTask(),
  ];
}
