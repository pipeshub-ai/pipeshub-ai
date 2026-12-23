import { compareAndSetConfig } from '../../../libs/secrets/updateConfig';
import { configCipher } from '../../../libs/secrets/configCipher';
import { setMigrationFlag } from '../../../libs/secrets/migrationFlag';
import { inject, injectable } from 'inversify';
import { Logger } from '../../../libs/services/logger.service';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import {
  ConfigurationManagerConfig,
  loadConfigurationManagerConfig,
} from '../config/config';
import { EncryptionService } from '../../../libs/encryptor/encryptor';
import { configPaths } from '../paths/paths';
import { randomUUID } from 'crypto';
import { CrawlingSchedulerService } from '../../crawling_manager/services/crawling_service';
import { AppConfig } from '../../tokens_manager/config/config';
import { ScheduledJobsBackfillMigration } from './migrations/scheduled_jobs_backfill.migration';
import { ChatKbFiltersMigration } from './migrations/chat_kb_filters.migration';
import { docStore } from '../../../libs/repositories/store-select';
import { AdminRoleMigration } from './migrations/admin_role.migration';
import { DocumentOrgIdBackfillMigration } from './migrations/document_orgid_backfill.migration';
import { ChatSessionsMigration } from './migrations/chat_sessions.migration';
import { UserGroupNameIndexMigration } from './migrations/user_group_name_index.migration';
import { SupersededChatIndexesMigration } from './migrations/superseded_chat_indexes.migration';
import { getOrgRepository } from '../../../libs/repositories/org';
import { SignInMethodsRemovalMigration } from './migrations/sign_in_methods_removal.migration';
import { DelegationLogRetentionMigration } from './migrations/delegation_log_retention.migration';
import { ServiceAccountKindBackfillMigration } from './migrations/service_account_kind_backfill.migration';
import { WebSearchDuckDuckGoDefaultMigration } from './migrations/web_search_duckduckgo_default.migration';
import { InstanceAppOwnerMigration } from './migrations/instance_app_owner.migration';
import { AgentChatsOutOfProjectsMigration } from './migrations/agent_chats_out_of_projects.migration';

const DEFAULT_CHAT_SESSIONS_MIGRATION_BATCH_SIZE = 10;

/**
 * A migration of conversation data that runs right after the chat sessions migration. It logs its
 * own outcome and never throws, so the boot continues.
 */
export type ConversationMigration = (
  logger: Logger,
  keyValueStoreService: KeyValueStoreService,
) => Promise<void>;

const conversationMigrations: ConversationMigration[] = [];

/** Adds migrations to run after the chat sessions migration, once each. Returns a function that removes them again. */
export function useConversationMigrations(
  ...migrations: ConversationMigration[]
): () => void {
  for (const migration of migrations) {
    if (!conversationMigrations.includes(migration)) {
      conversationMigrations.push(migration);
    }
  }
  return () => {
    for (const migration of migrations) {
      const at = conversationMigrations.indexOf(migration);
      if (at >= 0) conversationMigrations.splice(at, 1);
    }
  };
}

export interface MigrationDependencies {
  scheduler: CrawlingSchedulerService;
  appConfig: AppConfig;
  /** `dynamicClientOrg` from `src/config.ts`, passed in: this module is itself exported from there. */
  dynamicClientOrg: () => Promise<string | null>;
}

@injectable()
export class MigrationService {
  private keyValueStoreService: KeyValueStoreService;
  private logger: Logger;
  private configManagerConfig: ConfigurationManagerConfig;

  constructor(
    @inject('Logger') logger: Logger,
    @inject('KeyValueStoreService') keyValueStoreService: KeyValueStoreService,
  ) {
    this.logger = logger;
    this.keyValueStoreService = keyValueStoreService;
    this.configManagerConfig = loadConfigurationManagerConfig();
  }

  async runMigration(deps: MigrationDependencies): Promise<void> {
    this.logger.info('Running migration...');
    // await this.aiModelsMigration();  NO LONGER NEEDED
    // Before the two below, which wait on the connector service. This one has
    // nothing to wait for — it reads Mongo and writes one key — and the
    // connector service reads that key during its own startup, so staging
    // after a wait that the connector service itself has to finish would
    // always miss the boot that introduced it.
    await this.serviceAccountKindBackfillMigration();
    // Every start: repairs the instance apps an older release stored (and an older process during a rolling upgrade).
    await this.instanceAppOwnerMigration(deps.dynamicClientOrg);
    // Until it runs, a policy may still name a removed sign-in method.
    await this.signInMethodsRemovalMigration();
    // Before anyone can use the upgraded server, so an organisation that relied on the old
    // implicit DuckDuckGo default never sees web search switch off.
    await this.webSearchDuckDuckGoDefaultMigration();
    await this.connectorSyncScheduleMigration(deps.scheduler, deps.appConfig);
    await this.chatKbFiltersMigration();
    await this.chatSessionsMigration();
    for (const migrate of conversationMigrations) {
      await migrate(this.logger, this.keyValueStoreService);
    }
    await this.agentChatsOutOfProjectsMigration();
    await this.adminRoleMigration();
    await this.userGroupNameIndexMigration();
    await this.delegationLogRetentionMigration();
    await this.supersededChatIndexesMigration();
    await this.documentOrgIdMigration();
    this.logger.info('✅ Migration completed');
  }

  async serviceAccountKindBackfillMigration(): Promise<void> {
    try {
      const result = await new ServiceAccountKindBackfillMigration(
        this.logger,
        this.keyValueStoreService,
        this.configManagerConfig.algorithm,
        this.configManagerConfig.secretKey,
      ).run();

      if (result.skipped) return;

      this.logger.info(
        '✅ Service accounts staged for the connector service to mark in the graph',
        result,
      );
    } catch (error) {
      this.logger.error('Service-account kind backfill failed', {
        error: error instanceof Error ? error.message : 'Unknown error',
      });
    }
  }

  async instanceAppOwnerMigration(
    dynamicClientOrg: () => Promise<string | null>,
  ): Promise<void> {
    try {
      await new InstanceAppOwnerMigration(this.logger, dynamicClientOrg).run();
    } catch (error) {
      this.logger.error(
        'Instance OAuth app repair failed; retried at the next start',
        {
          error: error instanceof Error ? error.message : 'Unknown error',
        },
      );
    }
  }

  async adminRoleMigration(): Promise<void> {
    // The PostgreSQL schema has the role column from the start.
    if (docStore() === 'postgres') return;
    this.logger.info('Migrating admin group membership to user.role');
    try {
      const result = await new AdminRoleMigration(
        this.logger,
        this.keyValueStoreService,
      ).run();

      if (result.errored > 0) {
        this.logger.warn(
          '⚠️  Admin-role migration finished with errors — will retry on next boot',
          result,
        );
      } else {
        this.logger.info('✅ Admin role migrated', result);
      }
    } catch (error) {
      this.logger.error('Admin-role migration failed', {
        error: error instanceof Error ? error.message : 'Unknown error',
      });
    }
  }

  async signInMethodsRemovalMigration(): Promise<void> {
    // A PostgreSQL install never held the removed methods.
    if (docStore() === 'postgres') return;
    this.logger.info('Removing SAML and OAuth from sign-in policies');
    try {
      const result = await new SignInMethodsRemovalMigration(
        this.logger,
        this.keyValueStoreService,
      ).run();

      if (result.errored > 0) {
        this.logger.warn(
          '⚠️  Sign-in methods removal finished with errors — will retry on next boot',
          result,
        );
      } else {
        this.logger.info('✅ Sign-in methods removed', result);
      }
    } catch (error) {
      this.logger.error('Sign-in methods removal failed', {
        error: error instanceof Error ? error.message : 'Unknown error',
      });
    }
  }

  async webSearchDuckDuckGoDefaultMigration(): Promise<void> {
    this.logger.info(
      'Keeping web search on for organisations that relied on DuckDuckGo',
    );
    try {
      const result = await new WebSearchDuckDuckGoDefaultMigration(
        this.logger,
        this.keyValueStoreService,
      ).run();

      if (result.errored > 0) {
        this.logger.warn(
          '⚠️  Web search default migration finished with errors — will retry on next boot',
          result,
        );
      } else {
        this.logger.info('✅ Web search default handled', result);
      }
    } catch (error) {
      this.logger.error('Web search default migration failed', {
        error: error instanceof Error ? error.message : 'Unknown error',
      });
    }
  }

  async userGroupNameIndexMigration(): Promise<void> {
    // PostgreSQL enforces one live group name per organisation with a partial unique index of its own.
    if (docStore() === 'postgres') return;
    // run() logs its own outcome and never throws.
    await new UserGroupNameIndexMigration(this.logger).run();
  }

  async delegationLogRetentionMigration(): Promise<void> {
    // The MongoDB TTL index is the only thing this moves; PostgreSQL events are removed by the TTL sweeper.
    if (docStore() === 'postgres') return;
    // Changing the retention constant does not move an index that already
    // exists; this does. run() logs its own outcome and never throws.
    await new DelegationLogRetentionMigration(this.logger).run();
  }

  async supersededChatIndexesMigration(): Promise<void> {
    // The chat indexes earlier schemas declared on MongoDB; PostgreSQL's come from its own migrations.
    if (docStore() === 'postgres') return;
    // run() logs its own outcome and never throws.
    await new SupersededChatIndexesMigration(this.logger).run();
  }

  async chatKbFiltersMigration(): Promise<void> {
    // These read legacy MongoDB collections that a PostgreSQL install never had.
    if (docStore() === 'postgres') return;
    this.logger.info('Migrating chat KB filters');
    try {
      const result = await new ChatKbFiltersMigration(
        this.logger,
        this.keyValueStoreService,
        this.configManagerConfig.algorithm,
        this.configManagerConfig.secretKey,
      ).run();

      if (result.errored > 0) {
        this.logger.warn(
          '⚠️  Chat KB-filters migration finished with errors — will retry on next boot',
          result,
        );
      } else {
        this.logger.info('✅ Chat KB filters migrated', result);
      }
    } catch (error) {
      this.logger.error('Chat KB-filters migration failed', {
        error: error instanceof Error ? error.message : 'Unknown error',
      });
    }
  }

  async chatSessionsMigration(): Promise<void> {
    if (docStore() === 'postgres') return;
    this.logger.info('Migrating legacy conversations into chatSessions');
    try {
      const configuredBatchSize = Number.parseInt(
        process.env.CHAT_SESSIONS_MIGRATION_BATCH_SIZE ?? '',
        10,
      );
      const batchSize =
        Number.isInteger(configuredBatchSize) && configuredBatchSize > 0
          ? configuredBatchSize
          : DEFAULT_CHAT_SESSIONS_MIGRATION_BATCH_SIZE;
      const result = await new ChatSessionsMigration(
        this.logger,
        this.keyValueStoreService,
        batchSize,
      ).run();

      if (result.errored > 0) {
        this.logger.warn(
          '⚠️  Chat sessions migration finished with errors — will retry unmigrated documents on next boot',
          result,
        );
      } else {
        this.logger.info('✅ Chat sessions migrated', result);
      }
    } catch (error) {
      this.logger.error('Chat sessions migration failed', {
        error: error instanceof Error ? error.message : 'Unknown error',
      });
    }
  }

  /** Every start, on both document stores: an agent chat is never in a project (after the chat sessions migration). */
  async agentChatsOutOfProjectsMigration(): Promise<void> {
    // run() logs its own counts; a failure is logged and the start goes on.
    await new AgentChatsOutOfProjectsMigration(this.logger)
      .run()
      .catch((error: unknown) =>
        this.logger.error('project.agent_chats_move_out_failed', {
          error_type: error instanceof Error ? error.name : typeof error,
        }),
      );
  }

  async documentOrgIdMigration(): Promise<void> {
    if (docStore() === 'postgres') return;
    this.logger.info('Migrating document orgId backfill');
    try {
      const result = await new DocumentOrgIdBackfillMigration(
        this.logger,
        this.keyValueStoreService,
      ).run();

      if (result.errored > 0) {
        this.logger.warn(
          '⚠️  Document orgId migration finished with errors — will retry on next boot',
          result,
        );
      } else {
        this.logger.info('✅ Document orgId migrated', result);
      }
    } catch (error) {
      this.logger.error('Document orgId migration failed', {
        error: error instanceof Error ? error.message : 'Unknown error',
      });
    }
  }

  async connectorSyncScheduleMigration(
    scheduler: CrawlingSchedulerService,
    appConfig: AppConfig,
  ): Promise<void> {
    this.logger.info('Migrating connector sync schedules');
    try {
      // On a completely fresh installation no organisation has been created yet,
      // so there can be no connectors to schedule. Mark the migration done
      // immediately rather than trying to reach the (possibly still booting)
      // Python connector service — this makes cold-start faster and avoids
      // unnecessary retry noise in the logs.
      const orgCount = await getOrgRepository().count();
      if (orgCount === 0) {
        this.logger.info(
          'No organisation found — fresh setup detected. ' +
            'Marking connector sync schedule migration as done without backfill.',
        );
        await setMigrationFlag(
          this.keyValueStoreService,
          configPaths.connectorSyncScheduledJobsMigrationV2,
          'true',
        );
        return;
      }

      const result = await new ScheduledJobsBackfillMigration(
        this.logger,
        this.keyValueStoreService,
        scheduler,
        appConfig,
      ).run();

      if (result.errored > 0) {
        this.logger.warn(
          '⚠️  Connector sync schedule migration finished with errors — will retry on next boot',
          result,
        );
      } else {
        this.logger.info('✅ Connector sync schedules migrated', result);
      }
    } catch (error) {
      this.logger.error('Connector sync schedule migration failed', {
        error: error instanceof Error ? error.message : 'Unknown error',
      });
    }
  }

  /**
   * Recreate the BullMQ job of any scheduled connector that lost it. Run on a timer: a schedule
   * written in the background after a save can fail, and nothing else would ever notice.
   */
  async repairConnectorSchedules(
    scheduler: CrawlingSchedulerService,
    appConfig: AppConfig,
  ): Promise<void> {
    try {
      const result = await new ScheduledJobsBackfillMigration(
        this.logger,
        this.keyValueStoreService,
        scheduler,
        appConfig,
        { maxAttempts: 1 },
      ).run({ ignoreDoneFlag: true });
      if (result.scheduled > 0 || result.errored > 0) {
        this.logger.warn(
          'Repaired connector sync schedules that were missing',
          result,
        );
      }
    } catch (error) {
      this.logger.error('Connector sync schedule repair failed', {
        error: error instanceof Error ? error.message : 'Unknown error',
      });
    }
  }

  async aiModelsMigration(): Promise<void> {
    this.logger.info('Migrating ai models configurations');
    const encryptedAIConfig = await this.keyValueStoreService.get<string>(
      configPaths.aiModels,
    );
    if (!encryptedAIConfig) {
      this.logger.info('No ai models configurations found');
      return;
    }
    const aiModels = JSON.parse(
      EncryptionService.getInstance(
        this.configManagerConfig.algorithm,
        this.configManagerConfig.secretKey,
      ).decrypt(encryptedAIConfig),
    );
    if (!aiModels) {
      this.logger.info('No ai models configurations found');
      return;
    }

    //  migrate llm configs
    const llmConfigs = aiModels['llm'];
    let isDefault = true;
    for (const llmConfig of llmConfigs) {
      if (!llmConfig.modelKey) {
        const modelKey = randomUUID();
        llmConfig.modelKey = modelKey;
        llmConfig.isDefault = isDefault;
        llmConfig.isMultiModel = false;
        isDefault = false;
      }
    }

    const embeddingConfigs = aiModels['embedding'];
    isDefault = true;
    for (const embeddingConfig of embeddingConfigs) {
      if (!embeddingConfig.modelKey) {
        const modelKey = randomUUID();
        embeddingConfig.modelKey = modelKey;
        embeddingConfig.isDefault = isDefault;
        embeddingConfig.isMultiModel = false;
        isDefault = false;
      }
    }

    aiModels['llm'] = llmConfigs;
    aiModels['embedding'] = embeddingConfigs;

    // Written only if the document is still the bytes that were migrated.
    await compareAndSetConfig(
      this.keyValueStoreService,
      configCipher(),
      configPaths.aiModels,
      encryptedAIConfig,
      aiModels,
    );

    this.logger.info('✅ Ai models configurations migrated');
  }
}
