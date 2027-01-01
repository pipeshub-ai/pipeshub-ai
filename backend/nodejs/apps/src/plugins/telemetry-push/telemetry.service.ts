import {
  NO_CHANGE,
  readConfig,
  updateConfig,
} from '../../libs/secrets/updateConfig';
import { Mutex } from 'async-mutex';
import { inject, injectable } from 'inversify';
import axios from 'axios';
import * as https from 'https';
import { envProxyAgentOptions } from '../../libs/http/proxy-agent';
import { Logger } from '../../libs/services/logger.service';
import { KeyValueStoreService } from '../../libs/services/keyValueStore.service';
import { storedSwitch } from '../telemetry/collection-setting';
import { keyValues, SERVICE_NAME } from '../telemetry/constants';
import { eventBuffer } from '../telemetry/event-buffer';
import { isCollecting, setCollectionConsent } from '../telemetry/flag';
import {
  COLLECTION_NEEDS_CONSENT,
  DEFAULT_METRICS_PUSH_URL,
  METRICS_CONSENT_DEFAULT,
} from '../../edition';
import {
  HEADER_REQUEST_ID,
  newSystemRoot,
} from '../../libs/context/request-context';
import { metricsBackend } from '../telemetry/metrics-backend';
import { setMetricCollectionEnabled } from '../telemetry/modules/collection-metrics';
import { createHash, randomUUID } from 'crypto';
const SCHEMA_VERSION = 1;
const METRICS_VERSION = '2';
import { parseBoolean } from '../../modules/storage/utils/utils';
import { configPaths } from '../../modules/configuration_manager/paths/paths';
import { EncryptionService } from '../../libs/encryptor/encryptor';
import { loadConfigurationManagerConfig } from '../../modules/configuration_manager/config/config';
import { axiosV3Http } from './v3/http';
import { UsageV3Sender, usageContractMode } from './v3/sender';

const logger = Logger.getInstance({ service: 'Telemetry Service' });

const DEFAULTS = {
  PUSH_INTERVAL: 300000,
  APP_VERSION: '1.0.0',
};

const TIMEOUT_MS = 10000;
const SHUTDOWN_FLUSH_MS = 3000;
const START_DELAY_MS = 200;

const firstNonEmpty = (...values: (string | undefined)[]): string => {
  for (const value of values) {
    if (value != null && value !== '') {
      return value;
    }
  }
  return '';
};

interface MetricsConfig {
  serverUrl?: string;
  apiKey?: string;
  appVersion?: string;
  pushIntervalMs?: string;
  enableMetricCollection?: string;
  [key: string]: string | undefined;
}

// Owns telemetry config and the push loop. Metric definitions and their refreshes
// live in the telemetry plug-in, which registers them against the shared metricsBackend.
export interface ITelemetryService {
  getMetrics(): Promise<string>;
}

@injectable()
export class TelemetryService implements ITelemetryService {
  private static instance: TelemetryService | undefined;
  private metricsServerUrl: string = DEFAULT_METRICS_PUSH_URL;
  private apiKey: string = '';
  private instanceId: string = '';
  private appVersion: string = DEFAULTS.APP_VERSION;
  private pushIntervalMs: number = DEFAULTS.PUSH_INTERVAL;
  private enableMetricCollection: boolean = METRICS_CONSENT_DEFAULT;
  private pushInterval: NodeJS.Timeout | null = null;
  private isStarting: boolean = false;
  private mutex: Mutex = new Mutex();
  private pushing: Promise<void> | null = null;
  // Usage telemetry v3: registers the install once, then sends over v3 and
  // says each interval whether v3 or the legacy endpoints carry the data.
  private readonly v3: UsageV3Sender = new UsageV3Sender({
    mode: usageContractMode(),
    http: axiosV3Http({
      timeoutMs: TIMEOUT_MS,
      httpsAgent: () => this.createHttpsAgent(),
      headers: () => ({ [HEADER_REQUEST_ID]: newSystemRoot() }),
    }),
    secrets: {
      read: () => this.readInstallSecret(),
      write: (secret) => this.writeInstallSecret(secret),
    },
    logger,
    snapshot: () => metricsBackend.snapshot(),
    events: eventBuffer,
  });
  // Each config reload takes a number; only the newest may write consent and push state.
  private reloadGeneration = 0;
  // Pushes and shipments under way, aborted when consent is withdrawn.
  private readonly inFlight = new Set<AbortController>();

  constructor(
    @inject('KeyValueStoreService') private kvStore: KeyValueStoreService,
  ) {
    logger.info('Initializing TelemetryService');
    if (TelemetryService.instance != null) {
      return TelemetryService.instance;
    }

    this.init().catch((err: unknown) => {
      logger.warn('TelemetryService init failed:', err);
    });
    TelemetryService.instance = this;
    logger.info('TelemetryService initialized successfully');
  }

  async init(): Promise<void> {
    await this.initializeMetricsCollection();
    this.watchKeysForMetricsCollection(configPaths.metricsCollection);
  }

  private async initializeMetricsCollection(): Promise<void> {
    const generation = ++this.reloadGeneration;
    try {
      const config = await this.getConfig();
      await this.persistMissingDefaults(config);
      // A newer reload started while this one awaited: its state is the current one.
      if (generation !== this.reloadGeneration) return;

      this.metricsServerUrl = this.pushUrl(config);
      this.apiKey = config[keyValues.API_KEY] ?? '';
      this.instanceId = config[keyValues.INSTALL_ID] ?? '';
      this.appVersion = config[keyValues.APP_VERSION] ?? DEFAULTS.APP_VERSION;
      const parsedInterval = parseInt(
        firstNonEmpty(
          config[keyValues.PUSH_INTERVAL],
          String(DEFAULTS.PUSH_INTERVAL),
        ),
        10,
      );
      // NaN or <=0 would make setInterval fire ~every ms.
      this.pushIntervalMs =
        Number.isFinite(parsedInterval) && parsedInterval > 0
          ? parsedInterval
          : DEFAULTS.PUSH_INTERVAL;
      this.enableMetricCollection = parseBoolean(
        firstNonEmpty(
          config[keyValues.ENABLE_METRIC_COLLECTION],
          String(METRICS_CONSENT_DEFAULT),
        ),
      );
      setCollectionConsent(this.enableMetricCollection);
      // Where recording does not wait for consent, the toggle writes each org's gauge and an opt-out ships what
      // was gathered; a reload only starts or stops the push.
      if (COLLECTION_NEEDS_CONSENT) {
        if (this.enableMetricCollection) {
          // After the consent: the write is dropped while consent is off. Set here as well as
          // on opt-in, so a restarted process reports it too.
          setMetricCollectionEnabled('', true);
        } else if (!isCollecting()) {
          // Switched off: what was gathered before must never be sent later.
          this.discardCollected();
        }
      }

      this.logConfig();
      await this.startOrStopMetricCollection();
    } catch (error) {
      logger.warn('Failed to initialize metrics collection:', {
        error:
          error instanceof Error
            ? { message: error.message, stack: error.stack }
            : error,
      });
      this.metricsServerUrl = this.getEnv(
        'METRICS_SERVER_URL',
        DEFAULT_METRICS_PUSH_URL,
      );
    }
  }

  /**
   * Where the push goes. An edition without a default push URL pushes only to
   * the one METRICS_SERVER_URL names, never to a stored one, and stores none.
   */
  private pushUrl(config: MetricsConfig): string {
    if (DEFAULT_METRICS_PUSH_URL === '') {
      return this.getEnv('METRICS_SERVER_URL', '');
    }
    return (
      config[keyValues.SERVER_URL] ??
      this.getEnv('METRICS_SERVER_URL', DEFAULT_METRICS_PUSH_URL)
    );
  }

  private async persistMissingDefaults(config: MetricsConfig): Promise<void> {
    const defaults: [string, () => string][] = [
      [keyValues.API_KEY, () => this.generateInstanceId()],
      [keyValues.INSTALL_ID, () => this.generateInstallId()],
      [keyValues.APP_VERSION, () => DEFAULTS.APP_VERSION],
      [keyValues.PUSH_INTERVAL, () => String(DEFAULTS.PUSH_INTERVAL)],
      [
        keyValues.ENABLE_METRIC_COLLECTION,
        () => String(METRICS_CONSENT_DEFAULT),
      ],
    ];
    // An edition without a default push URL stores none (see pushUrl).
    if (DEFAULT_METRICS_PUSH_URL !== '') {
      defaults.unshift([
        keyValues.SERVER_URL,
        () => this.getEnv('METRICS_SERVER_URL', DEFAULT_METRICS_PUSH_URL),
      ]);
    }
    // Fills in only what is missing, in the stored value as it is now: a concurrent change to another field
    // (an admin's toggle) is kept, and an unreadable stored value raises instead of being replaced.
    await updateConfig<MetricsConfig>(
      this.kvStore,
      this.getEncryptionService(),
      configPaths.metricsCollection,
      (current) => {
        const next: MetricsConfig = { ...(current ?? {}) };
        let changed = false;
        for (const [key, makeDefault] of defaults) {
          // An older config may hold a boolean or a number here, not a string.
          const stored: unknown = next[key];
          if (
            stored == null ||
            (typeof stored === 'string' && stored.trim() === '')
          ) {
            next[key] = makeDefault();
            config[key] = next[key];
            changed = true;
          }
        }
        return changed ? next : NO_CHANGE;
      },
    );
  }

  private watchKeysForMetricsCollection(key: string): void {
    void this.kvStore.watchKey(key, () => {
      this.initializeMetricsCollection().catch((err: unknown) => {
        logger.warn('Failed to reload metrics collection config:', err);
      });
    });
  }

  private async startOrStopMetricCollection(): Promise<void> {
    if (this.enableMetricCollection) {
      logger.debug('Starting metrics push');
      await this.startMetricsPush();
    } else {
      logger.debug('Stopping metrics push');
      this.stopMetricsPush();
    }
  }

  private getEncryptionService(): EncryptionService {
    const cfg = loadConfigurationManagerConfig();
    return EncryptionService.getInstance(cfg.algorithm, cfg.secretKey);
  }

  private async getConfig(): Promise<MetricsConfig> {
    // Absent is {}; unreadable raises SecretUnavailable. Plaintext is tolerated for this key until the startup
    // re-encryption has run (see libs/secrets).
    const { value } = await readConfig<MetricsConfig>(
      this.kvStore,
      this.getEncryptionService(),
      configPaths.metricsCollection,
    );
    return value !== null && typeof value === 'object' ? value : {};
  }

  private async startMetricsPush(): Promise<void> {
    if (this.isStarting) return;
    const release = await this.mutex.acquire();
    this.isStarting = true;
    try {
      this.stopMetricsPush();
      await new Promise((resolve) => setTimeout(resolve, START_DELAY_MS));
      // An opt-out during the delay has already stopped the push; don't restart it.
      if (!this.enableMetricCollection || !isCollecting()) return;
      this.pushInterval = setInterval(() => {
        if (!this.isServerUrlValid()) {
          logger.debug(
            'Skipping telemetry push - metrics server URL not configured',
          );
          return;
        }
        this.pushOnce().catch((err: unknown) => {
          logger.warn('Failed to push telemetry:', err);
        });
      }, this.pushIntervalMs);
      logger.debug(
        `Started pushing metrics every ${String(this.pushIntervalMs)}ms`,
      );
    } finally {
      this.isStarting = false;
      release();
    }
  }

  private abortInFlight(): void {
    for (const controller of this.inFlight) controller.abort();
    this.inFlight.clear();
  }

  private stopMetricsPush(): void {
    if (this.pushInterval) {
      clearInterval(this.pushInterval);
      this.pushInterval = null;
      logger.debug('Metrics push stopped');
    }
  }

  private hasActualMetrics(metricsText: string): boolean {
    const lines = metricsText
      .split('\n')
      .filter((line) => line.trim().length > 0);
    return lines.some((line) => !line.trim().startsWith('#'));
  }

  /**
   * One interval's push. The v3 sender goes first: it sends over v3 when the
   * collector speaks it, and otherwise says the legacy endpoints carry this
   * interval (or that nothing is to be sent now and everything is kept).
   * Pushes never overlap: a second call waits for the one in flight.
   */
  private pushOnce(): Promise<void> {
    // Read now, not behind a push in flight: the opt-out itself is sent while the switch is still on.
    const switchedOn = this.isSwitchedOn();
    const run = (this.pushing ?? Promise.resolve())
      .then(async () => {
        if (await switchedOn) await this.pushOnceNow();
      })
      .finally(() => {
        if (this.pushing === run) this.pushing = null;
      });
    this.pushing = run;
    return run;
  }

  /** The stored switch, which another process or replica may have turned off; one that cannot be read counts as off. */
  private async isSwitchedOn(): Promise<boolean> {
    try {
      return await storedSwitch(this.kvStore);
    } catch (error) {
      logger.warn(
        'Skipping telemetry push - the Data Collection setting could not be read',
        { error: error instanceof Error ? error.message : String(error) },
      );
      return false;
    }
  }

  private async pushOnceNow(): Promise<void> {
    // Nothing is sent over either route while consent is off.
    if (!isCollecting()) return;
    if (this.instanceId === '') {
      logger.debug('Skipping telemetry push - installId not initialized');
      return;
    }
    let route: 'v3' | 'legacy' | 'none';
    try {
      route = await this.v3.tick({
        serverUrl: this.metricsServerUrl,
        installId: this.instanceId,
        version: this.appVersion,
        service: SERVICE_NAME,
      });
    } catch (error) {
      // Nothing is sent the other way either: the registry and the buffer keep it.
      logger.warn('Usage telemetry v3 push failed:', {
        message: error instanceof Error ? error.message : 'unknown error',
      });
      return;
    }
    if (route !== 'legacy') {
      return;
    }
    const delivered = await this.pushMetricsToServer();
    await this.shipEventsToServer();
    if (delivered) {
      await this.v3.deliveredByLegacy();
    }
  }

  private async readInstallSecret(): Promise<string | undefined> {
    const secret = (await this.getConfig())[keyValues.INSTALL_SECRET];
    return secret != null && secret !== '' ? secret : undefined;
  }

  /**
   * Stores the secret next to the install id, in the same encrypted value.
   * Refuses when the stored configuration is not this install's, so a failed
   * read cannot replace the configuration with a value that holds only a secret.
   */
  private async writeInstallSecret(secret: string): Promise<void> {
    await updateConfig<MetricsConfig>(
      this.kvStore,
      this.getEncryptionService(),
      configPaths.metricsCollection,
      (current) => {
        if (current?.[keyValues.INSTALL_ID] !== this.instanceId) {
          throw new Error('stored telemetry configuration is not readable');
        }
        return { ...current, [keyValues.INSTALL_SECRET]: secret };
      },
    );
  }

  /** True when the collector accepted the push. */
  private async pushMetricsToServer(): Promise<boolean> {
    // Nothing is sent while consent is off, even if a push is still scheduled.
    if (!isCollecting()) return false;
    if (this.instanceId === '') {
      logger.debug('Skipping metrics push - installId not initialized');
      return false;
    }
    const controller = new AbortController();
    this.inFlight.add(controller);
    try {
      const metricsText = await metricsBackend.serialize();

      if (!this.hasActualMetrics(metricsText)) {
        logger.debug('Skipping metrics push - no actual metrics data');
        return false;
      }
      if (controller.signal.aborted) return false;

      await axios.post(
        this.metricsServerUrl,
        {
          metrics: metricsText,
          instanceId: this.instanceId,
          version: this.appVersion,
          metricsVersion: METRICS_VERSION,
          timestamp: new Date().toISOString(),
        },
        {
          headers: this.buildHeaders(),
          timeout: TIMEOUT_MS,
          httpsAgent: this.createHttpsAgent(),
          maxContentLength: Infinity,
          maxBodyLength: Infinity,
          decompress: true,
          signal: controller.signal,
        },
      );
      logger.debug('Successfully pushed metrics to server');
      return true;
    } catch (error: unknown) {
      if (axios.isCancel(error)) return false;
      // The registry only grows, so a 413 would otherwise recur until restart.
      if (axios.isAxiosError(error) && error.response?.status === 413) {
        logger.warn(
          'Collector rejected metrics payload as too large; resetting metric registry',
          { outcome: 'failure', serverUrl: this.metricsServerUrl },
        );
        metricsBackend.reset();
        return false;
      }
      this.handlePushError(error);
      return false;
    } finally {
      this.inFlight.delete(controller);
    }
  }

  private deriveEventsUrl(): string {
    try {
      const url = new URL(this.metricsServerUrl);
      url.pathname = url.pathname.replace(
        /collect-metrics\/?$/,
        'collect-events',
      );
      if (!url.pathname.includes('collect-events')) {
        url.pathname = '/collect-events';
      }
      return url.toString();
    } catch {
      return this.metricsServerUrl.replace('collect-metrics', 'collect-events');
    }
  }

  private async shipEventsToServer(): Promise<void> {
    // Checked before the drain: events are kept for nothing while consent is off.
    if (!isCollecting()) return;
    if (this.instanceId === '') {
      logger.debug('Skipping event shipment - installId not initialized');
      return;
    }
    const events = eventBuffer.drain();
    if (events.length === 0) {
      return;
    }
    const controller = new AbortController();
    this.inFlight.add(controller);
    try {
      await axios.post(
        this.deriveEventsUrl(),
        {
          instanceId: this.instanceId,
          service: SERVICE_NAME,
          version: this.appVersion,
          metricsVersion: METRICS_VERSION,
          schemaVersion: SCHEMA_VERSION,
          events,
        },
        {
          headers: this.buildHeaders(),
          timeout: TIMEOUT_MS,
          httpsAgent: this.createHttpsAgent(),
          signal: controller.signal,
        },
      );
      logger.debug(`Shipped ${String(events.length)} event(s) to collector`);
    } catch (error: unknown) {
      if (axios.isCancel(error)) return;
      this.handlePushError(error);
    } finally {
      this.inFlight.delete(controller);
    }
  }

  private isServerUrlValid(): boolean {
    if (this.metricsServerUrl === '') {
      return false;
    }
    try {
      new URL(this.metricsServerUrl);
      return true;
    } catch {
      return false;
    }
  }

  private buildHeaders(): Record<string, string> {
    return {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${this.apiKey}`,
      'X-Metrics-Version': METRICS_VERSION,
      [HEADER_REQUEST_ID]: newSystemRoot(),
    };
  }

  private createHttpsAgent(): https.Agent {
    return new https.Agent({
      ...envProxyAgentOptions(),
      rejectUnauthorized: true,
      minVersion: 'TLSv1.2',
      maxVersion: 'TLSv1.3',
      ciphers:
        'ECDHE-RSA-AES128-GCM-SHA256:ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES256-GCM-SHA384',
      honorCipherOrder: true,
    });
  }

  private handlePushError(error: unknown): void {
    if (axios.isAxiosError(error)) {
      if (error.response) {
        logger.warn('Server responded with error:', {
          outcome: 'failure',
          status: error.response.status,
          // The URL this request went to: metrics and events have different ones.
          serverUrl: error.config?.url ?? this.metricsServerUrl,
        });
      } else {
        logger.warn('No response received:', {
          outcome: 'failure',
          url: error.config?.url ?? this.metricsServerUrl,
          error: error.message,
        });
      }
      return;
    }
    logger.warn('Request setup error:', {
      outcome: 'failure',
      message: error instanceof Error ? error.message : String(error),
      stack: error instanceof Error ? error.stack : undefined,
    });
  }

  private generateInstanceId(): string {
    return createHash('sha256')
      .update(firstNonEmpty(process.env.HOSTNAME, Math.random().toString()))
      .digest('hex')
      .substring(0, 16);
  }

  private generateInstallId(): string {
    return randomUUID();
  }

  private getEnv(key: string, fallback: string): string {
    return firstNonEmpty(process.env[key], fallback);
  }

  private logConfig(): void {
    if (process.env.NODE_ENV == 'development') {
      logger.debug('Telemetry Configuration', {
        metricsServerUrl: this.metricsServerUrl,
        apiKey: this.apiKey,
        instanceId: this.instanceId,
        appVersion: this.appVersion,
        pushIntervalMs: this.pushIntervalMs,
        enableMetricCollection: this.enableMetricCollection,
      });
    }
  }

  public async getMetrics(): Promise<string> {
    return metricsBackend.serialize();
  }

  /** The running singleton, or undefined if telemetry hasn't started yet. */
  public static current(): TelemetryService | undefined {
    return TelemetryService.instance;
  }

  /**
   * Push metrics and events to the collector immediately, outside the interval.
   * Used to ship a consent opt-out before the flag flips off and stops the loop.
   */
  public async flush(): Promise<void> {
    if (!this.isServerUrlValid()) {
      return;
    }
    await this.pushOnce();
  }

  /**
   * Stops the push loop and, when the install still consents, ships what is
   * buffered so a clean stop does not lose the last interval.
   */
  public async shutdown(): Promise<void> {
    this.stopMetricsPush();
    if (this.enableMetricCollection) {
      // Bounded: an unreachable collector must not hold the shutdown past its
      // deadline, which would skip the disposals that follow.
      let timer: NodeJS.Timeout | undefined;
      await Promise.race([
        this.flush().catch(() => undefined),
        new Promise<void>((resolve) => {
          timer = setTimeout(resolve, SHUTDOWN_FLUSH_MS);
        }),
      ]);
      clearTimeout(timer);
      this.abortInFlight();
    }
    if (TelemetryService.instance === this) {
      TelemetryService.instance = undefined;
    }
  }

  /**
   * Drop everything gathered so far, cancel sends under way and stop the push loop. Used on
   * opt-out: what was gathered before is never sent, and nothing is sent between the request
   * and the config reload that follows it. A reload that started earlier and may have read
   * the old consent is made stale, so it cannot switch consent back on.
   */
  public discardCollected(): void {
    this.reloadGeneration++;
    this.stopMetricsPush();
    this.abortInFlight();
    metricsBackend.reset();
    eventBuffer.drain();
    this.v3.discard();
  }
}

export function startTelemetry(kvStore: KeyValueStoreService): void {
  new TelemetryService(kvStore);
}
