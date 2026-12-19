import { randomBytes } from 'crypto';

import { EncryptionService } from '../../../libs/encryptor/encryptor';
import { Logger } from '../../../libs/services/logger.service';
import { ARANGO_DB_NAME, MONGO_DB_NAME } from '../../../libs/enums/db.enum';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { loadConfigurationManagerConfig } from '../../configuration_manager/config/config';
import { configPaths } from '../../configuration_manager/paths/paths';
import { DefaultMcpScopes } from '../../oauth_provider/config/scopes.config';
import { normalizeUrl } from '../utils/utils';
import { envFlag } from '../../../libs/utils/env-flags';
import { safeCause } from '../../../libs/errors/backend-error';
import { parseKvObject } from '../../../libs/utils/kv-object.utils';

// JSON.parse's message quotes the start of what it read: here, decrypted config. Log `safeCause(error)`, never the error.
const logger = Logger.getInstance({ service: 'ConfigService' });

// Define interfaces for all service configurations
export interface SmtpConfig {
  host: string;
  port: number;
  username?: string;
  password?: string;
  fromEmail: string;
  /** Absent means on; only an explicit `false` turns sending off. */
  enabled?: boolean;
}

export const SIGNING_SECRET_BYTES = 32;
export const SIGNING_SECRETS_ROTATE_ID_FIELD = 'signingSecretsRotateId';
const SIGNING_SECRETS_CAS_MAX_RETRIES = 5;

export const randomKeyGenerator = (): string =>
  randomBytes(SIGNING_SECRET_BYTES).toString('hex');

/** The first of these environment variables that is set and not empty, else 3000. */
const portFromEnv = (...names: string[]): string => {
  for (const name of names) {
    const value = process.env[name];
    if (value !== undefined && value !== '') return value;
  }
  return '3000';
};

/**
 * The address a browser on this machine reaches the app at when no public URL
 * is set. APP_PORT is the host port Docker publishes the app on, which differs
 * from PORT (the port inside the container) when a second copy runs on 3200.
 */
export const localPublicOrigin = (): string =>
  `http://localhost:${portFromEnv('APP_PORT', 'PORT')}`;

/** What the fallback stored before it knew APP_PORT: the container's own port. */
const containerPortOrigin = (): string =>
  `http://localhost:${portFromEnv('PORT')}`;

export const resolveFrontendPublicUrl = (storedEndpoint = ''): string => {
  const stored = normalizeUrl(storedEndpoint);
  // A copy that booted before this fix stored the container-port default; on
  // another published port it would keep sending sign-ins to that port.
  const staleDefault =
    stored === containerPortOrigin() && stored !== localPublicOrigin();
  return (
    normalizeUrl(process.env.FRONTEND_PUBLIC_URL!) ||
    (staleDefault ? '' : stored) ||
    localPublicOrigin()
  );
};

export interface KafkaConfig {
  brokers: string[];
  ssl?: boolean;
  sasl?: {
    mechanism: 'plain' | 'scram-sha-256' | 'scram-sha-512';
    username: string;
    password: string;
  };
}

/**
 * SEC-D-06: the broker login the environment declares wins over a stored one for the same brokers, so an install
 * whose Kafka config was stored before the bundled broker required SCRAM (or before KAFKA_PASSWORD rotated) moves
 * onto the login without anyone editing the store. A config pointing at other brokers (an admin's external Kafka)
 * is the admin's, and stays as stored. Returns null when nothing changes.
 */
export const reconcileKafkaLogin = (
  stored: KafkaConfig,
  fromEnv: KafkaConfig,
): KafkaConfig | null => {
  if (!fromEnv.sasl) return null;
  const brokerSet = (brokers: string[] = []): string =>
    brokers
      .map((b) => b.trim())
      .sort()
      .join(',');
  if (brokerSet(stored.brokers) !== brokerSet(fromEnv.brokers)) return null;
  const login = stored.sasl;
  if (
    login &&
    login.mechanism === fromEnv.sasl.mechanism &&
    login.username === fromEnv.sasl.username &&
    login.password === fromEnv.sasl.password &&
    Boolean(stored.ssl) === Boolean(fromEnv.ssl)
  ) {
    return null;
  }
  return { ...stored, ssl: fromEnv.ssl, sasl: fromEnv.sasl };
};

export interface RedisConfig {
  host: string;
  port: number;
  username?: string;
  password?: string;
  tls?: boolean;
  db?: number;
}

export interface MongoConfig {
  uri: string;
  db: string;
}

export interface QdrantConfig {
  port: number;
  apiKey: string;
  host: string;
  grpcPort: number;
}

export interface ArangoConfig {
  url: string;
  db: string;
  username: string;
  password: string;
}

export interface EtcdConfig {
  host: string;
  port: number;
  dialTimeout: number;
}

export interface EncryptionConfig {
  key: string;
  algorithm: string;
}

export interface DefaultStorageConfig {
  storageType: string;
  endpoint: string;
}

/** `/services/endpoints` service, key under it, and the variable that sets it. */
export const SANDBOX_PLANE_ENDPOINTS = [
  ['sandboxBroker', 'endpoint', 'SANDBOX_BROKER_BACKEND'],
  ['egressProxy', 'controlEndpoint', 'EGRESS_PROXY_CONTROL_BACKEND'],
  ['modelGateway', 'endpoint', 'MODEL_GATEWAY_BACKEND'],
  ['toolGateway', 'endpoint', 'TOOL_GATEWAY_BACKEND'],
] as const;

/** `"<service>.<key>"` → URL, for the addresses that are configured. */
export type SandboxPlaneEndpoints = Partial<Record<string, string>>;

// Main Config Service
export class ConfigService {
  private static instance: ConfigService;
  private keyValueStoreService: KeyValueStoreService;
  private configManagerConfig: any;
  private encryptionService: EncryptionService;

  private constructor() {
    this.configManagerConfig = loadConfigurationManagerConfig();
    this.keyValueStoreService = KeyValueStoreService.getInstance(
      this.configManagerConfig,
    );
    this.encryptionService = EncryptionService.getInstance(
      this.configManagerConfig.algorithm,
      this.configManagerConfig.secretKey,
    );
  }

  public static getInstance(): ConfigService {
    if (!ConfigService.instance) {
      ConfigService.instance = new ConfigService();
    }
    return ConfigService.instance;
  }

  public async connect(): Promise<void> {
    await this.keyValueStoreService.connect();
  }

  private async getEncryptedConfig<T>(
    configPath: string,
    fallbackEnvVars: Record<string, any>,
  ): Promise<T> {
    try {
      const encryptedConfig =
        await this.keyValueStoreService.get<string>(configPath);

      // If config exists in ETCD
      if (encryptedConfig) {
        return JSON.parse(this.encryptionService.decrypt(encryptedConfig)) as T;
      }
      const fallbackConfig = fallbackEnvVars as T;
      await this.saveConfigToEtcd(configPath, fallbackConfig);

      return fallbackConfig;
    } catch (error) {
      logger.warn('Stored config unreadable; using the environment defaults', {
        path: configPath,
        error: safeCause(error),
      });
      return fallbackEnvVars as T;
    }
  }

  // Save config to ETCD
  private async saveConfigToEtcd<T>(
    configPath: string,
    config: T,
  ): Promise<void> {
    try {
      // Encrypt the config before saving
      const encryptedConfig = this.encryptionService.encrypt(
        JSON.stringify(config),
      );

      // Save to key-value store
      await this.keyValueStoreService.set(configPath, encryptedConfig);
    } catch (error) {
      throw error;
    }
  }

  // SMTP Configuration
  public async getSmtpConfig(): Promise<SmtpConfig | null> {
    const encryptedConfig = await this.keyValueStoreService.get<string>(
      configPaths.smtp,
    );
    if (encryptedConfig) {
      const config = JSON.parse(
        this.encryptionService.decrypt(encryptedConfig),
      ) as SmtpConfig;
      // An admin turned email off: the mail service must behave as if none is set.
      return config.enabled === false ? null : config;
    }
    return null;
  }

  // Kafka Configuration (supports standard Kafka and AWS MSK with SASL/SCRAM)
  public async getKafkaConfig(): Promise<KafkaConfig> {
    const fromEnv: KafkaConfig = {
      brokers: process.env.KAFKA_BROKERS
        ? process.env.KAFKA_BROKERS.split(',')
        : [],
      ssl: process.env.KAFKA_SSL === 'true',
      ...(process.env.KAFKA_USERNAME && {
        sasl: {
          mechanism: (process.env.KAFKA_SASL_MECHANISM || 'scram-sha-512') as 'plain' | 'scram-sha-256' | 'scram-sha-512',
          username: process.env.KAFKA_USERNAME,
          password: process.env.KAFKA_PASSWORD!,
        },
      }),
    };
    const config = await this.getEncryptedConfig<KafkaConfig>(
      configPaths.broker.kafka,
      fromEnv,
    );
    const reconciled = reconcileKafkaLogin(config, fromEnv);
    if (!reconciled) return config;
    await this.saveConfigToEtcd(configPaths.broker.kafka, reconciled);
    return reconciled;
  }

  // Redis Configuration
  public async getRedisConfig(): Promise<RedisConfig> {
    await this.saveConfigToEtcd(configPaths.keyValueStore.redis, {
      host: process.env.REDIS_HOST!,
      port: parseInt(process.env.REDIS_PORT!, 10),
      username: process.env.REDIS_USERNAME,
      password: process.env.REDIS_PASSWORD,
      tls: process.env.REDIS_TLS === 'true',
      db: parseInt(process.env.REDIS_DB || '0', 10),
    });

    return this.getEncryptedConfig<RedisConfig>(
      configPaths.keyValueStore.redis,
      {
        host: process.env.REDIS_HOST!,
        port: parseInt(process.env.REDIS_PORT!, 10),
        username: process.env.REDIS_USERNAME,
        password: process.env.REDIS_PASSWORD,
        tls: process.env.REDIS_TLS === 'true',
        db: parseInt(process.env.REDIS_DB || '0', 10),
      },
    );
  }

  // MongoDB Configuration
  public async getMongoConfig(): Promise<MongoConfig> {
    
    await this.saveConfigToEtcd(configPaths.db.mongodb, {
      uri: process.env.MONGO_URI!,
      db: MONGO_DB_NAME,
    });

    return this.getEncryptedConfig<MongoConfig>(configPaths.db.mongodb, {
      uri: process.env.MONGO_URI!,
      db: MONGO_DB_NAME,
    });
  }

  // Qdrant Configuration
  public async getQdrantConfig(): Promise<QdrantConfig> {
    // https + prefer_grpc required for managed Qdrant Cloud (TLS on 6333/6334).
    const qdrantHttps = (process.env.QDRANT_HTTPS || 'false').toLowerCase() === 'true';
    const qdrantPreferGrpc =
      (process.env.QDRANT_PREFER_GRPC || 'true').toLowerCase() === 'true';

    await this.saveConfigToEtcd(configPaths.db.qdrant, {
      apiKey: process.env.QDRANT_API_KEY!,
      host: process.env.QDRANT_HOST || 'localhost',
      port: parseInt(process.env.QDRANT_PORT || '6333', 10),
      grpcPort: parseInt(process.env.QDRANT_GRPC_PORT || '6334', 10),
      https: qdrantHttps,
      prefer_grpc: qdrantPreferGrpc,
    });

    return this.getEncryptedConfig<QdrantConfig>(configPaths.db.qdrant, {
      apiKey: process.env.QDRANT_API_KEY!,
      host: process.env.QDRANT_HOST || 'localhost',
      port: parseInt(process.env.QDRANT_PORT || '6333', 10),
      grpcPort: parseInt(process.env.QDRANT_GRPC_PORT || '6334', 10),
      https: qdrantHttps,
      prefer_grpc: qdrantPreferGrpc,
    });
  }

  // Arango Configuration
  public async getArangoConfig(): Promise<ArangoConfig> {
    await this.saveConfigToEtcd(configPaths.db.arangodb, {
      url: process.env.ARANGO_URL!,
      db: ARANGO_DB_NAME,
      username: process.env.ARANGO_USERNAME!,
      password: process.env.ARANGO_PASSWORD!,
    });

    return this.getEncryptedConfig<ArangoConfig>(configPaths.db.arangodb, {
      url: process.env.ARANGO_URL!,
      db: ARANGO_DB_NAME,
      username: process.env.ARANGO_USERNAME!,
      password: process.env.ARANGO_PASSWORD!,
    });
  }

  // ETCD Configuration
  public async getEtcdConfig(): Promise<EtcdConfig> {
    return {
      host: process.env.ETCD_HOST!,
      port: parseInt(process.env.ETCD_PORT!, 10),
      dialTimeout: parseInt(process.env.ETCD_DIAL_TIMEOUT!, 10),
    };
  }

  // Get Common Backend URL

  public async getAuthBackendUrl(): Promise<string> {
    const url =
      (await this.keyValueStoreService.get<string>(configPaths.endpoint)) ||
      '{}';

    let parsedUrl = parseKvObject(url);

    // Preserve existing `auth` object if it exists, otherwise create a new one
    parsedUrl.auth = {
      ...parsedUrl.auth,
      endpoint:
        normalizeUrl(parsedUrl.auth?.endpoint) ||
        `http://localhost:${process.env.PORT ?? 3000}`,
    };

    // Save the updated object back to configPaths.endpoint
    await this.keyValueStoreService.set<string>(
      configPaths.endpoint,
      JSON.stringify(parsedUrl),
    );

    return parsedUrl.auth.endpoint;
  }

  public async getCommunicationBackendUrl(): Promise<string> {
    const url =
      (await this.keyValueStoreService.get<string>(configPaths.endpoint)) ||
      '{}';

    let parsedUrl = parseKvObject(url);

    // Preserve existing `auth` object if it exists, otherwise create a new one
    parsedUrl.communication = {
      ...parsedUrl.communication,
      endpoint:
        normalizeUrl(parsedUrl.communication?.endpoint) ||
        `http://localhost:${process.env.PORT ?? 3000}`,
    };

    // Save the updated object back to configPaths.endpoint
    await this.keyValueStoreService.set<string>(
      configPaths.endpoint,
      JSON.stringify(parsedUrl),
    );

    return parsedUrl.communication.endpoint;
  }

  public async getKbBackendUrl(): Promise<string> {
    const url =
      (await this.keyValueStoreService.get<string>(configPaths.endpoint)) ||
      '{}';

    let parsedUrl = parseKvObject(url);

    // Preserve existing `auth` object if it exists, otherwise create a new one
    parsedUrl.kb = {
      ...parsedUrl.kb,
      endpoint:
        normalizeUrl(parsedUrl.kb?.endpoint) ||
        `http://localhost:${process.env.PORT ?? 3000}`,
    };

    // Save the updated object back to configPaths.endpoint
    await this.keyValueStoreService.set<string>(
      configPaths.endpoint,
      JSON.stringify(parsedUrl),
    );

    return parsedUrl.kb.endpoint;
  }

  public async getEsBackendUrl(): Promise<string> {
    const url =
      (await this.keyValueStoreService.get<string>(configPaths.endpoint)) ||
      '{}';

    let parsedUrl = parseKvObject(url);

    // Preserve existing `auth` object if it exists, otherwise create a new one
    parsedUrl.es = {
      ...parsedUrl.es,
      endpoint:
        normalizeUrl(parsedUrl.es?.endpoint) ||
        `http://localhost:${process.env.PORT ?? 3000}`,
    };

    // Save the updated object back to configPaths.endpoint
    await this.keyValueStoreService.set<string>(
      configPaths.endpoint,
      JSON.stringify(parsedUrl),
    );

    return parsedUrl.es.endpoint;
  }

  public async getCmBackendUrl(): Promise<string> {
    const url =
      (await this.keyValueStoreService.get<string>(configPaths.endpoint)) ||
      '{}';

    let parsedUrl = parseKvObject(url);

    // Preserve existing `auth` object if it exists, otherwise create a new one
    parsedUrl.cm = {
      ...parsedUrl.cm,
      endpoint:
        normalizeUrl(parsedUrl.cm?.endpoint) ||
        `http://localhost:${process.env.PORT ?? 3000}`,
    };

    // Save the updated object back to configPaths.endpoint
    await this.keyValueStoreService.set<string>(
      configPaths.endpoint,
      JSON.stringify(parsedUrl),
    );

    return parsedUrl.cm.endpoint;
  }

  public async getTokenBackendUrl(): Promise<string> {
    const url =
      (await this.keyValueStoreService.get<string>(configPaths.endpoint)) ||
      '{}';

    let parsedUrl = parseKvObject(url);

    // Preserve existing `auth` object if it exists, otherwise create a new one
    parsedUrl.tokenBackend = {
      ...parsedUrl.tokenBackend,
      endpoint:
        normalizeUrl(parsedUrl.tokenBackend?.endpoint) ||
        `http://localhost:${process.env.PORT ?? 3000}`,
    };

    // Save the updated object back to configPaths.endpoint
    await this.keyValueStoreService.set<string>(
      configPaths.endpoint,
      JSON.stringify(parsedUrl),
    );

    return parsedUrl.tokenBackend.endpoint;
  }

  public async getConnectorUrl(): Promise<string> {
    const url =
      (await this.keyValueStoreService.get<string>(configPaths.endpoint)) ||
      '{}';

    let parsedUrl = parseKvObject(url);

    // Preserve existing `auth` object if it exists, otherwise create a new one
    parsedUrl.connectors = {
      ...parsedUrl.connectors,
      endpoint: normalizeUrl(process.env.CONNECTOR_BACKEND!) || normalizeUrl(parsedUrl.connectors?.endpoint),
      publicEndpoint:
        normalizeUrl(process.env.CONNECTOR_PUBLIC_BACKEND!) ||
        normalizeUrl(parsedUrl.connectors?.publicEndpoint),
    };

    // Save the updated object back to configPaths.endpoint
    await this.keyValueStoreService.set<string>(
      configPaths.endpoint,
      JSON.stringify(parsedUrl),
    );
    return parsedUrl.connectors.endpoint;
  }
  public async getConnectorPublicUrl(): Promise<string> {
    const url =
      (await this.keyValueStoreService.get<string>(configPaths.endpoint)) ||
      '{}';

    let parsedUrl = parseKvObject(url);
    return normalizeUrl(parsedUrl.connectors.publicEndpoint) || normalizeUrl(process.env.CONNECTOR_PUBLIC_BACKEND!);
  }

  public async getIndexingUrl(): Promise<string> {
    const url =
      (await this.keyValueStoreService.get<string>(configPaths.endpoint)) ||
      '{}';

    let parsedUrl = parseKvObject(url);

    // Preserve existing `auth` object if it exists, otherwise create a new one
    parsedUrl.indexing = {
      ...parsedUrl.indexing,
      endpoint: normalizeUrl(process.env.INDEXING_BACKEND!) || normalizeUrl(parsedUrl.indexing?.endpoint),
    };

    // Save the updated object back to configPaths.endpoint
    await this.keyValueStoreService.set<string>(
      configPaths.endpoint,
      JSON.stringify(parsedUrl),
    );
    return parsedUrl.indexing.endpoint;
  }
  public async getIamBackendUrl(): Promise<string> {
    const url =
      (await this.keyValueStoreService.get<string>(configPaths.endpoint)) ||
      '{}';

    let parsedUrl = parseKvObject(url);

    // Preserve existing `auth` object if it exists, otherwise create a new one
    parsedUrl.iam = {
      ...parsedUrl.iam,
      endpoint:
        normalizeUrl(parsedUrl.iam?.endpoint) ||
        `http://localhost:${process.env.PORT ?? 3000}`,
    };

    // Save the updated object back to configPaths.endpoint
    await this.keyValueStoreService.set<string>(
      configPaths.endpoint,
      JSON.stringify(parsedUrl),
    );

    return parsedUrl.iam.endpoint;
  }
  public async getStorageBackendUrl(): Promise<string> {
    const url =
      (await this.keyValueStoreService.get<string>(configPaths.endpoint)) ||
      '{}';

    let parsedUrl = parseKvObject(url);

    // Preserve existing `auth` object if it exists, otherwise create a new one
    parsedUrl.storage = {
      ...parsedUrl.storage,
      endpoint:
        normalizeUrl(parsedUrl.storage?.endpoint) ||
        `http://localhost:${process.env.PORT ?? 3000}`,
    };

    // Save the updated object back to configPaths.endpoint
    await this.keyValueStoreService.set<string>(
      configPaths.endpoint,
      JSON.stringify(parsedUrl),
    );

    return parsedUrl.storage.endpoint;
  }

  public async getFrontendUrl(): Promise<string> {
    const url =
      (await this.keyValueStoreService.get<string>(configPaths.endpoint)) ||
      '{}';

    let parsedUrl = parseKvObject(url);

    // Preserve existing `auth` object if it exists, otherwise create a new one
    parsedUrl.frontend = {
      ...parsedUrl.frontend,
      publicEndpoint: resolveFrontendPublicUrl(
        parsedUrl.frontend?.publicEndpoint,
      ),
    };

    // Save the updated object back to configPaths.endpoint
    await this.keyValueStoreService.set<string>(
      configPaths.endpoint,
      JSON.stringify(parsedUrl),
    );

    return parsedUrl.frontend.publicEndpoint;
  }

  public async getAiBackendUrl(): Promise<string> {
    const url =
      (await this.keyValueStoreService.get<string>(configPaths.endpoint)) ||
      '{}';

    let parsedUrl = parseKvObject(url);

    // Preserve existing `auth` object if it exists, otherwise create a new one
    parsedUrl.queryBackend = {
      ...parsedUrl.queryBackend,
      endpoint:
        normalizeUrl(process.env.QUERY_BACKEND!) ||
        normalizeUrl(parsedUrl.queryBackend?.endpoint) ||
        `http://localhost:8000`,
    };

    // Save the updated object back to configPaths.endpoint
    await this.keyValueStoreService.set<string>(
      configPaths.endpoint,
      JSON.stringify(parsedUrl),
    );

    return parsedUrl.queryBackend.endpoint;
  }

  /**
   * Sandbox broker, egress proxy control plane and the two gateways: the
   * Python processes read these from /services/endpoints. An unset variable
   * keeps what is stored, and an address never configured stays absent: the
   * egress proxy treats a missing gateway as not configured.
   */
  public async getSandboxPlaneEndpoints(): Promise<SandboxPlaneEndpoints> {
    const url =
      (await this.keyValueStoreService.get<string>(configPaths.endpoint)) ||
      '{}';
    const parsedUrl = parseKvObject(url) as Record<
      string,
      Record<string, unknown> | undefined
    >;
    const found: SandboxPlaneEndpoints = {};
    let changed = false;
    for (const [service, key, envName] of SANDBOX_PLANE_ENDPOINTS) {
      const fromEnv = normalizeUrl(process.env[envName] ?? '');
      const storedRaw = parsedUrl[service]?.[key];
      const stored = normalizeUrl(
        typeof storedRaw === 'string' ? storedRaw : '',
      );
      if (fromEnv && fromEnv !== stored) {
        parsedUrl[service] = { ...parsedUrl[service], [key]: fromEnv };
        changed = true;
      }
      const effective = fromEnv || stored;
      if (effective) {
        found[`${service}.${key}`] = effective;
      }
    }
    if (changed) {
      await this.keyValueStoreService.set<string>(
        configPaths.endpoint,
        JSON.stringify(parsedUrl),
      );
    }
    return found;
  }

  public async getStorageConfig(): Promise<DefaultStorageConfig> {
    const url =
      (await this.keyValueStoreService.get<string>(configPaths.endpoint)) ||
      '{}';

    let parsedUrl = parseKvObject(url);

    // Preserve existing `auth` object if it exists, otherwise create a new one
    parsedUrl.storage = {
      ...parsedUrl.storage,
      endpoint:
        normalizeUrl(parsedUrl.storage?.endpoint) ||
        `http://localhost:${process.env.PORT ?? 3000}`,
    };

    // Save the updated object back to configPaths.endpoint
    await this.keyValueStoreService.set<string>(
      configPaths.endpoint,
      JSON.stringify(parsedUrl),
    );
    let storageConfig =
      (await this.keyValueStoreService.get<string>(
        configPaths.storageService,
      )) || '{}';

    const parsedConfig = parseKvObject(storageConfig);
    let storageType = parsedConfig.storageType;
    if (!storageType) {
      storageType = 'local';
      await this.keyValueStoreService.set<string>(
        configPaths.storageService,
        JSON.stringify({
          storageType,
        }),
      );
    }
    return { storageType, endpoint: parsedUrl.storage.endpoint };
  }

  // Stored secrets are never overwritten on upgrade. install.sh
  // --rotate-signing-secrets writes a new ROTATE_SIGNING_SECRETS id; that is
  // the only path that replaces jwtSecret / scopedJwtSecret / cookieSecret.
  private secretFromEnvOrGenerated(envName: string): string {
    const seeded = process.env[envName]?.trim();
    return seeded || randomKeyGenerator();
  }

  private applySigningSecretsRotation(parsedKeys: Record<string, string>): boolean {
    const rotateId = process.env.ROTATE_SIGNING_SECRETS?.trim();
    if (!rotateId || parsedKeys[SIGNING_SECRETS_ROTATE_ID_FIELD] === rotateId) {
      return false;
    }
    // Env JWT_SECRET / SCOPED_JWT_SECRET / COOKIE_SECRET seed first boot only.
    // Reusing them here would no-op rotation when those vars are still set.
    parsedKeys.jwtSecret = randomKeyGenerator();
    parsedKeys.scopedJwtSecret = randomKeyGenerator();
    parsedKeys.cookieSecret = randomKeyGenerator();
    parsedKeys[SIGNING_SECRETS_ROTATE_ID_FIELD] = rotateId;
    logger.warn(
      'Rotated JWT/cookie signing secrets (ROTATE_SIGNING_SECRETS). Existing sessions and service tokens are now invalid.',
    );
    return true;
  }

  private async getOrCreateSecret(
    field: 'jwtSecret' | 'scopedJwtSecret' | 'cookieSecret',
    envName: string,
  ): Promise<string> {
    for (let attempt = 0; attempt < SIGNING_SECRETS_CAS_MAX_RETRIES; attempt++) {
      const encryptedCurrent =
        (await this.keyValueStoreService.get<string>(configPaths.secretKeys)) ??
        null;
      let parsedKeys: Record<string, string> = {};
      if (encryptedCurrent) {
        parsedKeys = JSON.parse(
          this.encryptionService.decrypt(encryptedCurrent),
        );
      }

      let dirty = this.applySigningSecretsRotation(parsedKeys);
      if (!parsedKeys[field]) {
        parsedKeys[field] = this.secretFromEnvOrGenerated(envName);
        dirty = true;
      }
      if (!dirty) {
        return parsedKeys[field];
      }

      const encryptedUpdated = this.encryptionService.encrypt(
        JSON.stringify(parsedKeys),
      );
      const wrote = await this.keyValueStoreService.compareAndSet(
        configPaths.secretKeys,
        encryptedCurrent,
        encryptedUpdated,
      );
      if (wrote) {
        return parsedKeys[field];
      }

      if (attempt === SIGNING_SECRETS_CAS_MAX_RETRIES - 1) {
        throw new Error(
          'Failed to persist signing secrets due to concurrent modification. Please retry.',
        );
      }
      await new Promise((resolve) => setTimeout(resolve, 50 * (attempt + 1)));
    }

    throw new Error('Failed to persist signing secrets.');
  }

  public async getJwtSecret(): Promise<string> {
    return this.getOrCreateSecret('jwtSecret', 'JWT_SECRET');
  }

  public async getScopedJwtSecret(): Promise<string> {
    return this.getOrCreateSecret('scopedJwtSecret', 'SCOPED_JWT_SECRET');
  }

  public async getCookieSecret(): Promise<string> {
    return this.getOrCreateSecret('cookieSecret', 'COOKIE_SECRET');
  }

  public async getOAuthBackendUrl(): Promise<string> {
    // Assuming the OAuth backend is the same as the auth backend
    // When oauth is served from different backend, this method should be overridden
    return this.getAuthBackendUrl();
  }

  // OAuth Provider Configuration

  /**
   * Initialize OAuth issuer configuration in the config store.
   * This should be called once during application startup/setup.
   * Separating this from the getter prevents race conditions when
   * multiple service instances start concurrently.
   */
  public async initializeOAuthIssuer(): Promise<void> {
    const url =
      (await this.keyValueStoreService.get<string>(configPaths.endpoint)) ||
      '{}';

    const parsedUrl = parseKvObject(url);

    parsedUrl.oauthProvider = {
      ...parsedUrl.oauthProvider,
      issuer: await this.getOAuthIssuer(),
    };

    await this.keyValueStoreService.set<string>(
      configPaths.endpoint,
      JSON.stringify(parsedUrl),
    );
  }

  /**
   * Get the OAuth issuer URL.
   * Priority: OAUTH_ISSUER env var > frontend URL (if it serves the API) > localhost fallback.
   */
  public async getOAuthIssuer(): Promise<string> {
    const explicit = normalizeUrl(process.env.OAUTH_ISSUER!);
    if (explicit) return explicit;

    const frontendUrl = await this.getFrontendUrl();

    if (frontendUrl.includes('localhost')) {
      return localPublicOrigin();
    }

    return frontendUrl;
  }

  public async getMcpScopes(): Promise<string[]> {
    const scopes = (process.env.MCP_SCOPES ?? '')
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean);
    // Callers read an empty list as "no cap", so a blank value (" " or ",") means unset, never "every scope".
    return scopes.length > 0 ? scopes : DefaultMcpScopes;
  }

  /** `MCP_SCOPES_VERSION`: the shipped list the operator's `MCP_SCOPES` was copied from; unset when the line predates it. */
  public getMcpScopesVersion(): Promise<string | undefined> {
    return Promise.resolve(process.env.MCP_SCOPES_VERSION);
  }

  public async getDeploymentConfig(): Promise<Record<string, string>> {
    let config: Record<string, string> = {};

    try {
      const raw = await this.keyValueStoreService.get<string>(configPaths.deployment);
      if (raw) {
        let parsed = JSON.parse(raw);
        if (typeof parsed === 'string') {
          parsed = JSON.parse(parsed);
        }
        if (typeof parsed === 'object' && parsed !== null) {
          config = parsed;
        }
      }
    } catch (error) {
      logger.warn(
        'Deployment config unreadable; rewriting it with the Node-owned keys only',
        { error: safeCause(error) },
      );
      config = {};
    }

    // Node.js owns messageBrokerType and kvStoreType — always overwrite from env
    config.messageBrokerType = (process.env.MESSAGE_BROKER || 'redis').toLowerCase();
    config.kvStoreType = (process.env.KV_STORE_TYPE || 'redis').toLowerCase();

    // dataStoreType and vectorDbType are owned by Python — never set defaults here

    await this.keyValueStoreService.set(configPaths.deployment, JSON.stringify(config));

    return config;
  }

  // A store or parse failure rejects: it is not "nothing written yet", and the health route reports it.
  public async readDeploymentConfig(): Promise<Record<string, string>> {
    const raw = await this.keyValueStoreService.get<string>(configPaths.deployment);
    if (raw) {
      let parsed = JSON.parse(raw);
      if (typeof parsed === 'string') {
        parsed = JSON.parse(parsed);
      }
      if (typeof parsed === 'object' && parsed !== null) {
        return parsed;
      }
    }
    return {};
  }

  // Single source of truth for whether multi-document transactions are usable.
  // Authoritative via REPLICA_SET_AVAILABLE; unset is treated as 'false' so the
  // app fails closed onto the non-transactional code path. The previous URI
  // heuristic was fragile under Helm (hostname is <release>-mongodb, not the
  // literal `mongodb` that docker-compose used) and could falsely report 'true'
  // against a standalone mongod, producing "Transaction numbers are only allowed
  // on a replica set member or mongos" at runtime. Every deployment path
  // (Helm chart, docker-compose) now sets this env var explicitly.
  public async getRsAvailable(): Promise<string> {
    return envFlag('REPLICA_SET_AVAILABLE') ? 'true' : 'false';
  }
}
