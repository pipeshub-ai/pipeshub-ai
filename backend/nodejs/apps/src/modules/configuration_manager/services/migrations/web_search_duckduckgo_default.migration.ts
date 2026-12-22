import { randomUUID } from 'crypto';
import { Logger } from '../../../../libs/services/logger.service';
import { KeyValueStoreService } from '../../../../libs/services/keyValueStore.service';
import { EncryptionService } from '../../../../libs/encryptor/encryptor';
import { getOrgRepository } from '../../../../libs/repositories/org';
import { configPaths } from '../../paths/paths';
import { loadConfigurationManagerConfig } from '../../config/config';
import { canSearch, WebSearchConfig } from '../../types/web-search.types';
import { setMigrationFlag } from '../../../../libs/secrets/migrationFlag';
import { NO_CHANGE, updateConfig } from '../../../../libs/secrets/updateConfig';

const MIGRATION_FLAG_DONE = 'true';
const DUCKDUCKGO_PROVIDER = 'duckduckgo';

export interface WebSearchDuckDuckGoDefaultResult {
  seeded: boolean;
  errored: number;
}

/**
 * One-time step for the release that stopped treating DuckDuckGo as the
 * implicit default web search provider. Until then an organisation that never
 * chose a provider searched with DuckDuckGo; without this, its web search
 * would switch off on upgrade. It stores DuckDuckGo as the default, the same
 * way an admin choosing it does, and never touches an organisation that has
 * already picked a provider. A fresh installation (no organisation yet) is not
 * seeded: it starts with web search not set up, as intended.
 */
export class WebSearchDuckDuckGoDefaultMigration {
  constructor(
    private readonly logger: Logger,
    private readonly kvStore: KeyValueStoreService,
  ) {}

  async run(): Promise<WebSearchDuckDuckGoDefaultResult> {
    const result: WebSearchDuckDuckGoDefaultResult = {
      seeded: false,
      errored: 0,
    };
    try {
      const flag = await this.kvStore.get<string>(
        configPaths.webSearchDuckDuckGoDefaultMigration,
      );
      if (flag === MIGRATION_FLAG_DONE) {
        this.logger.info(
          'Web search DuckDuckGo default already handled; skipping',
        );
        return result;
      }
    } catch (error) {
      // Seeding on a guess could switch web search back on after an admin removed it.
      result.errored += 1;
      this.logger.warn(
        'Failed to read the web search default flag; will retry on next boot',
        { error: error instanceof Error ? error.message : 'Unknown error' },
      );
      return result;
    }

    try {
      if ((await getOrgRepository().count()) > 0) {
        result.seeded = await this.seedDefault();
      }
      await setMigrationFlag(
        this.kvStore,
        configPaths.webSearchDuckDuckGoDefaultMigration,
        MIGRATION_FLAG_DONE,
      );
    } catch (error) {
      // No flag, so the next boot tries again; nothing was overwritten.
      result.errored += 1;
      this.logger.error('Web search DuckDuckGo default migration failed', {
        error: error instanceof Error ? error.message : 'Unknown error',
      });
    }
    return result;
  }

  private async seedDefault(): Promise<boolean> {
    return seedDuckDuckGoDefault(this.kvStore);
  }
}

/**
 * Stores DuckDuckGo as the default web search provider in `store`, unless a
 * provider that can search is already the default. True when it stored it. An
 * edition whose web search settings live per organisation seeds each
 * organisation's store.
 */
export async function seedDuckDuckGoDefault(
  store: Pick<KeyValueStoreService, 'get' | 'compareAndSet'>,
): Promise<boolean> {
  const config = loadConfigurationManagerConfig();
  const encryption = EncryptionService.getInstance(
    config.algorithm,
    config.secretKey,
  );
  let seeded = false;
  // A value that cannot be read throws (503) and is left as it is: seeding
  // over it would replace every stored provider. A lost race is read again.
  await updateConfig<WebSearchConfig>(
    store,
    encryption,
    configPaths.webSearch,
    (stored) => {
      seeded = false;
      const current = stored ?? { providers: [] };
      const providers = Array.isArray(current.providers)
        ? current.providers
        : [];
      if (providers.some((p) => p.isDefault && canSearch(p.provider))) {
        return NO_CHANGE;
      }
      for (const provider of providers) {
        provider.isDefault = false;
      }
      const existing = providers.find(
        (p) => p.provider === DUCKDUCKGO_PROVIDER,
      );
      if (existing) {
        existing.isDefault = true;
      } else {
        providers.push({
          provider: DUCKDUCKGO_PROVIDER,
          configuration: {},
          providerKey: randomUUID(),
          isDefault: true,
        });
      }
      seeded = true;
      return { ...current, providers };
    },
  );
  return seeded;
}
