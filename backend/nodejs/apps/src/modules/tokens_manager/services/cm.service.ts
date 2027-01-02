import { isDeepStrictEqual } from 'util';
import {
  type StoredConfig,
  NO_CHANGE,
  decodeStored,
  updateConfig,
} from '../../../libs/secrets/updateConfig';
import { randomBytes } from 'crypto';
import { ConfigConflict } from '../../../libs/errors/encryption.errors';

import { EncryptionService } from '../../../libs/encryptor/encryptor';
import { Logger } from '../../../libs/services/logger.service';
import { ARANGO_DB_NAME, MONGO_DB_NAME } from '../../../libs/enums/db.enum';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { loadConfigurationManagerConfig } from '../../configuration_manager/config/config';
import { configPaths } from '../../configuration_manager/paths/paths';
import { DefaultMcpScopes } from '../../oauth_provider/config/scopes.config';
import { CONNECTOR_INGEST_SCOPE } from '../../../libs/utils/ingest-scope';
import { normalizeUrl } from '../utils/utils';
import { envFlag } from '../../../libs/utils/env-flags';
import { parseKvObject } from '../../../libs/utils/kv-object.utils';

import {
  assertMayCreateSettings,
  settingsRefusal,
  endEmptyStart,
  holdsNoSettings,
} from '../../../libs/config/empty-redis-guard';
import {
  KeyValueStoreType,
  StoreType,
} from '../../../libs/keyValueStore/constants/KeyValueStoreType';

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
/** The signing secrets, each with the variable that can seed it at the first boot. */
const SIGNING_SECRETS = {
  jwtSecret: 'JWT_SECRET',
  scopedJwtSecret: 'SCOPED_JWT_SECRET',
  cookieSecret: 'COOKIE_SECRET',
} as const;
type SigningSecret = keyof typeof SIGNING_SECRETS;
const SIGNING_SECRET_FIELDS = Object.keys(SIGNING_SECRETS) as SigningSecret[];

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

export const KAFKA_CONFIG_FROM_ENV = 'KAFKA_CONFIG_FROM_ENV';

/**
 * Whether brokers, TLS and login come from the environment at every start, as one set (the Helm chart sets this for an
 * external Kafka). Only "true" says so; any other value stops the service, as in the Python services.
 */
export const kafkaConfigFromEnv = (): boolean => {
  const value = process.env[KAFKA_CONFIG_FROM_ENV] ?? '';
  if (value !== '' && value !== 'true') {
    throw new Error(`${KAFKA_CONFIG_FROM_ENV} must be "true" or unset`);
  }
  return value === 'true';
};

/**
 * SEC-D-06: the broker login the environment declares wins over a stored one for the same brokers, so an install
 * whose Kafka config was stored before the bundled broker required SCRAM (or before KAFKA_PASSWORD rotated) moves
 * onto the login without anyone editing the store. A config pointing at other brokers (an admin's external Kafka)
 * is the admin's, and stays as stored. Returns null when nothing changes.
 *
 * Without a login, only KAFKA_SSL=true is followed: Compose sets KAFKA_SSL=false by default, and that must not turn
 * off TLS a stored config has.
 */
export const reconcileKafkaLogin = (
  stored: KafkaConfig,
  fromEnv: KafkaConfig,
): KafkaConfig | null => {
  const brokerSet = (brokers: string[] = []): string =>
    brokers
      .map((b) => b.trim())
      .sort()
      .join(',');
  if (brokerSet(stored.brokers) !== brokerSet(fromEnv.brokers)) return null;
  if (!fromEnv.sasl) {
    return fromEnv.ssl && !stored.ssl ? { ...stored, ssl: true } : null;
  }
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
    // The environment is the answer only when nothing is stored. A stored value that cannot be read
    // (wrong SECRET_KEY, damaged) raises SecretUnavailable: it is never replaced by the environment.
    const encryptedConfig =
      await this.keyValueStoreService.get<string>(configPath);

    if (encryptedConfig) {
      return decodeStored<T>(
        configPath,
        encryptedConfig,
        this.encryptionService,
      );
    }
    const fallbackConfig = fallbackEnvVars as T;
    await this.saveConfigToEtcd(configPath, fallbackConfig);

    return fallbackConfig;
  }

  /**
   * Read-modify-write of the endpoints record through updateConfig: written only if nobody changed it since it was
   * read, and not written at all when nothing changed. Returns the record as it is stored afterwards.
   */
  private async updateEndpoints(
    mutate: (endpoints: StoredConfig) => void,
  ): Promise<StoredConfig> {
    let result: StoredConfig = {};
    await updateConfig<StoredConfig>(
      this.keyValueStoreService,
      this.encryptionService,
      configPaths.endpoint,
      (current) => {
        const next = structuredClone(current ?? {});
        mutate(next);
        result = next;
        return current !== null &&
          JSON.stringify(next) === JSON.stringify(current)
          ? NO_CHANGE
          : next;
      },
    );
    return result;
  }

  // Save config to ETCD
  private async saveConfigToEtcd<T>(
    configPath: string,
    config: T,
  ): Promise<void> {
    // Written only when the stored value differs; a stored value that cannot be read raises instead of being replaced.
    await updateConfig<T>(
      this.keyValueStoreService,
      this.encryptionService,
      configPath,
      (current) =>
        current !== null && JSON.stringify(current) === JSON.stringify(config)
          ? NO_CHANGE
          : config,
    );
  }

  // SMTP Configuration
  public async getSmtpConfig(): Promise<SmtpConfig | null> {
    const encryptedConfig = await this.keyValueStoreService.get<string>(
      configPaths.smtp,
    );
    if (encryptedConfig) {
      const config = decodeStored<SmtpConfig>(
        configPaths.smtp,
        encryptedConfig,
        this.encryptionService,
      );
      // An admin turned email off: the mail service must behave as if none is set.
      return config.enabled === false ? null : config;
    }
    return null;
  }

  // The environment is the whole configuration. The record follows it, for whatever reads the record only.
  private async storeDeclaredKafkaConfig(
    fromEnv: KafkaConfig,
  ): Promise<KafkaConfig> {
    const brokers = fromEnv.brokers.map((b) => b.trim()).filter(Boolean);
    if (brokers.length === 0) {
      throw new Error(`${KAFKA_CONFIG_FROM_ENV}=true needs KAFKA_BROKERS`);
    }
    const declared: KafkaConfig = { ...fromEnv, brokers };
    const stored = await this.getEncryptedConfig<KafkaConfig>(
      configPaths.broker.kafka,
      declared,
    );
    if (!isDeepStrictEqual(stored, declared)) {
      await this.saveConfigToEtcd(configPaths.broker.kafka, declared);
    }
    return declared;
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
          mechanism: (process.env.KAFKA_SASL_MECHANISM || 'scram-sha-512') as
            'plain' | 'scram-sha-256' | 'scram-sha-512',
          username: process.env.KAFKA_USERNAME,
          password: process.env.KAFKA_PASSWORD!,
        },
      }),
    };
    if (kafkaConfigFromEnv()) {
      return this.storeDeclaredKafkaConfig(fromEnv);
    }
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
    const parsedUrl = await this.updateEndpoints((parsedUrl) => {
      // Preserve existing `auth` object if it exists, otherwise create a new one
      parsedUrl.auth = {
        ...parsedUrl.auth,
        endpoint:
          normalizeUrl(parsedUrl.auth?.endpoint) ||
          `http://localhost:${process.env.PORT ?? 3000}`,
      };
    });

    return parsedUrl.auth.endpoint;
  }

  public async getCommunicationBackendUrl(): Promise<string> {
    const parsedUrl = await this.updateEndpoints((parsedUrl) => {
      // Preserve existing `auth` object if it exists, otherwise create a new one
      parsedUrl.communication = {
        ...parsedUrl.communication,
        endpoint:
          normalizeUrl(parsedUrl.communication?.endpoint) ||
          `http://localhost:${process.env.PORT ?? 3000}`,
      };
    });

    return parsedUrl.communication.endpoint;
  }

  public async getKbBackendUrl(): Promise<string> {
    const parsedUrl = await this.updateEndpoints((parsedUrl) => {
      // Preserve existing `auth` object if it exists, otherwise create a new one
      parsedUrl.kb = {
        ...parsedUrl.kb,
        endpoint:
          normalizeUrl(parsedUrl.kb?.endpoint) ||
          `http://localhost:${process.env.PORT ?? 3000}`,
      };
    });

    return parsedUrl.kb.endpoint;
  }

  public async getEsBackendUrl(): Promise<string> {
    const parsedUrl = await this.updateEndpoints((parsedUrl) => {
      // Preserve existing `auth` object if it exists, otherwise create a new one
      parsedUrl.es = {
        ...parsedUrl.es,
        endpoint:
          normalizeUrl(parsedUrl.es?.endpoint) ||
          `http://localhost:${process.env.PORT ?? 3000}`,
      };
    });

    return parsedUrl.es.endpoint;
  }

  public async getCmBackendUrl(): Promise<string> {
    const parsedUrl = await this.updateEndpoints((parsedUrl) => {
      // Preserve existing `auth` object if it exists, otherwise create a new one
      parsedUrl.cm = {
        ...parsedUrl.cm,
        endpoint:
          normalizeUrl(parsedUrl.cm?.endpoint) ||
          `http://localhost:${process.env.PORT ?? 3000}`,
      };
    });

    return parsedUrl.cm.endpoint;
  }

  public async getTokenBackendUrl(): Promise<string> {
    const parsedUrl = await this.updateEndpoints((parsedUrl) => {
      // Preserve existing `auth` object if it exists, otherwise create a new one
      parsedUrl.tokenBackend = {
        ...parsedUrl.tokenBackend,
        endpoint:
          normalizeUrl(parsedUrl.tokenBackend?.endpoint) ||
          `http://localhost:${process.env.PORT ?? 3000}`,
      };
    });

    return parsedUrl.tokenBackend.endpoint;
  }

  public async getConnectorUrl(): Promise<string> {
    const parsedUrl = await this.updateEndpoints((parsedUrl) => {
      // Preserve existing `auth` object if it exists, otherwise create a new one
      parsedUrl.connectors = {
        ...parsedUrl.connectors,
        endpoint:
          normalizeUrl(process.env.CONNECTOR_BACKEND!) ||
          normalizeUrl(parsedUrl.connectors?.endpoint),
        publicEndpoint:
          normalizeUrl(process.env.CONNECTOR_PUBLIC_BACKEND!) ||
          normalizeUrl(parsedUrl.connectors?.publicEndpoint),
      };
    });
    return parsedUrl.connectors.endpoint;
  }
  public async getConnectorPublicUrl(): Promise<string> {
    const url =
      (await this.keyValueStoreService.get<string>(configPaths.endpoint)) ||
      '{}';

    const parsedUrl = parseKvObject(url);
    return (
      normalizeUrl(parsedUrl.connectors.publicEndpoint) ||
      normalizeUrl(process.env.CONNECTOR_PUBLIC_BACKEND!)
    );
  }

  public async getIndexingUrl(): Promise<string> {
    const parsedUrl = await this.updateEndpoints((parsedUrl) => {
      // Preserve existing `auth` object if it exists, otherwise create a new one
      parsedUrl.indexing = {
        ...parsedUrl.indexing,
        endpoint:
          normalizeUrl(process.env.INDEXING_BACKEND!) ||
          normalizeUrl(parsedUrl.indexing?.endpoint),
      };
    });
    return parsedUrl.indexing.endpoint;
  }
  public async getIamBackendUrl(): Promise<string> {
    const parsedUrl = await this.updateEndpoints((parsedUrl) => {
      // Preserve existing `auth` object if it exists, otherwise create a new one
      parsedUrl.iam = {
        ...parsedUrl.iam,
        endpoint:
          normalizeUrl(parsedUrl.iam?.endpoint) ||
          `http://localhost:${process.env.PORT ?? 3000}`,
      };
    });

    return parsedUrl.iam.endpoint;
  }
  public async getStorageBackendUrl(): Promise<string> {
    const parsedUrl = await this.updateEndpoints((parsedUrl) => {
      // Preserve existing `auth` object if it exists, otherwise create a new one
      parsedUrl.storage = {
        ...parsedUrl.storage,
        endpoint:
          normalizeUrl(parsedUrl.storage?.endpoint) ||
          `http://localhost:${process.env.PORT ?? 3000}`,
      };
    });

    return parsedUrl.storage.endpoint;
  }

  public async getFrontendUrl(): Promise<string> {
    const parsedUrl = await this.updateEndpoints((parsedUrl) => {
      // Preserve existing `auth` object if it exists, otherwise create a new one
      parsedUrl.frontend = {
        ...parsedUrl.frontend,
        publicEndpoint: resolveFrontendPublicUrl(
          parsedUrl.frontend?.publicEndpoint,
        ),
      };
    });

    return parsedUrl.frontend.publicEndpoint;
  }

  public async getAiBackendUrl(): Promise<string> {
    const parsedUrl = await this.updateEndpoints((parsedUrl) => {
      // Preserve existing `auth` object if it exists, otherwise create a new one
      parsedUrl.queryBackend = {
        ...parsedUrl.queryBackend,
        endpoint:
          normalizeUrl(process.env.QUERY_BACKEND!) ||
          normalizeUrl(parsedUrl.queryBackend?.endpoint) ||
          `http://localhost:8000`,
      };
    });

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
    const parsedUrl = await this.updateEndpoints((parsedUrl) => {
      // Preserve existing `auth` object if it exists, otherwise create a new one
      parsedUrl.storage = {
        ...parsedUrl.storage,
        endpoint:
          normalizeUrl(parsedUrl.storage?.endpoint) ||
          `http://localhost:${process.env.PORT ?? 3000}`,
      };
    });
    let storageConfig =
      (await this.keyValueStoreService.get<string>(
        configPaths.storageService,
      )) || '{}';

    const parsedConfig = parseKvObject(storageConfig);
    let storageType = parsedConfig.storageType;
    if (!storageType) {
      storageType = 'local';
      // Only if nobody has stored a storage type since the read above.
      await updateConfig<StoredConfig>(
        this.keyValueStoreService,
        this.encryptionService,
        configPaths.storageService,
        (current) =>
          current?.storageType
            ? NO_CHANGE
            : { ...(current ?? {}), storageType },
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

  private applySigningSecretsRotation(
    parsedKeys: Record<string, string>,
  ): boolean {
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

  /**
   * The three signing secrets, from one read of the entry. A process that needs more than one takes them from here:
   * read one by one, they can come from two entries when the stored one is lost and made again in between.
   */
  public async getSigningSecrets(): Promise<Record<SigningSecret, string>> {
    return this.signingSecrets(SIGNING_SECRET_FIELDS);
  }

  /**
   * Reads the entry and makes those of `wanted` that it lacks. A process that needs one secret makes no other: the
   * variables that seed those are the API's, and need not be set for it.
   */
  private async signingSecrets(
    wanted: readonly SigningSecret[],
  ): Promise<Record<SigningSecret, string>> {
    // Making the entry from nothing is guarded here, for every process that loads this configuration
    const { storeType } = this.configManagerConfig as ReturnType<
      typeof loadConfigurationManagerConfig
    >;
    // decided before the write: it may make the entry only where this says so
    let mayMake = storeType !== KeyValueStoreType.toString(StoreType.Redis);
    if (!mayMake && (await holdsNoSettings(this.keyValueStoreService)))
      mayMake = await assertMayCreateSettings(
        process.env,
        this.keyValueStoreService,
      );
    const secrets = { jwtSecret: '', scopedJwtSecret: '', cookieSecret: '' };
    try {
      await updateConfig<Record<string, string>>(
        this.keyValueStoreService,
        this.encryptionService,
        configPaths.secretKeys,
        (current, present) => {
          // only a key that is not there is missing, as the guard counts it
          if (!present && !mayMake) throw settingsRefusal(process.env);
          const parsedKeys: Record<string, string> = { ...(current ?? {}) };
          let dirty = this.applySigningSecretsRotation(parsedKeys);
          // all in one write: an entry lost between two of them would mix secrets of two entries
          for (const name of wanted) {
            const stored = parsedKeys[name];
            secrets[name] =
              stored || this.secretFromEnvOrGenerated(SIGNING_SECRETS[name]);
            if (stored) continue;
            parsedKeys[name] = secrets[name];
            dirty = true;
          }
          return dirty ? parsedKeys : NO_CHANGE;
        },
        { maxAttempts: SIGNING_SECRETS_CAS_MAX_RETRIES },
      );
    } catch (error) {
      if (error instanceof ConfigConflict) {
        // The tsconfig lib predates ErrorOptions, so the cause cannot be passed; the message is what callers log.
        // eslint-disable-next-line preserve-caught-error
        throw new Error(
          'Failed to persist signing secrets due to concurrent modification. Please retry.',
        );
      }
      throw error;
    }
    // a code accepts one empty start, not every later loss while this process runs
    endEmptyStart(process.env);
    return secrets;
  }

  public async getJwtSecret(): Promise<string> {
    return (await this.signingSecrets(['jwtSecret'])).jwtSecret;
  }

  public async getScopedJwtSecret(): Promise<string> {
    return (await this.signingSecrets(['scopedJwtSecret'])).scopedJwtSecret;
  }

  public async getCookieSecret(): Promise<string> {
    return (await this.signingSecrets(['cookieSecret'])).cookieSecret;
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
    const issuer = await this.getOAuthIssuer();
    await this.updateEndpoints((endpoints) => {
      endpoints.oauthProvider = { ...endpoints.oauthProvider, issuer };
    });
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
      // The push scope is never granted from configuration.
      .filter((s) => s && s !== CONNECTOR_INGEST_SCOPE);
    // Callers read an empty list as "no cap", so a blank value (" " or ",") means unset, never "every scope".
    return scopes.length > 0 ? scopes : DefaultMcpScopes;
  }

  /** `MCP_SCOPES_VERSION`: the shipped list the operator's `MCP_SCOPES` was copied from; unset when the line predates it. */
  public getMcpScopesVersion(): Promise<string | undefined> {
    return Promise.resolve(process.env.MCP_SCOPES_VERSION);
  }

  public async getDeploymentConfig(): Promise<Record<string, string>> {
    // A store failure or an unreadable value propagates; the fields Python owns are never replaced by nothing.
    let config: Record<string, string> = {};
    await updateConfig<Record<string, string>>(
      this.keyValueStoreService,
      this.encryptionService,
      configPaths.deployment,
      (current) => {
        const next = { ...(current ?? {}) };
        // Node.js owns messageBrokerType and kvStoreType: always overwrite from env
        next.messageBrokerType = (
          process.env.MESSAGE_BROKER || 'redis'
        ).toLowerCase();
        next.kvStoreType = (process.env.KV_STORE_TYPE || 'redis').toLowerCase();
        // dataStoreType and vectorDbType are owned by Python: never set defaults here
        config = next;
        return current !== null &&
          JSON.stringify(next) === JSON.stringify(current)
          ? NO_CHANGE
          : next;
      },
    );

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
