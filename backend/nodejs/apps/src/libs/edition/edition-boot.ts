import type { Express } from 'express';
import type { Container } from 'inversify';
import type { Logger } from '../services/logger.service';
import type { TopicDefinition } from '../types/messaging.types';
import { noopSeatGuard, type SeatGuard } from './seat-guard';
import { noopSignInGate, type SignInGate } from './sign-in-gate';
import type { AppConfig } from '../../modules/tokens_manager/config/config';
import type { ConfigurationManagerConfig } from '../../modules/configuration_manager/config/config';
import type { StorageReplicaProblemReader } from '../../modules/storage/utils/replicas';
import type {
  JanitorDeps,
  JanitorKv,
  JanitorTask,
} from '../services/janitor/types';

/** Extra Content-Security-Policy sources an edition's pages load from. */
export interface EditionCspSources {
  connectSrc: string[];
  scriptSrc: string[];
  frameSrc: string[];
}

/** Containers an edition's boot hooks may need; any can be missing. */
export interface EditionContainers {
  entityManager?: Container;
  auth?: Container;
  /** OAuth apps, personal access tokens and service tokens. */
  oauthProvider?: Container;
  mcpServers?: Container;
  skills?: Container;
}

/**
 * Start-up and shutdown hooks an edition can supply through config.ts.
 * app.ts calls each at a fixed point; this build supplies noopEditionBoot.
 */
export interface EditionBoot {
  /** Extra broker topics created with the required ones. */
  topics: TopicDefinition[];
  /** Added to the built-in source lists of the pages' CSP (ADR-WEB-01). */
  cspSources: EditionCspSources;
  /** How many people the install may add; app.ts installs it at start-up. */
  seatGuard: SeatGuard;
  /** Which sign-in methods are held back now; app.ts installs it at start-up. */
  signInGate: SignInGate;
  /**
   * Every organization whose ways in a sign-in or mail change made for `orgId` can take away, itself included: a
   * change holds the admin lock of each. app.ts installs it at start-up.
   */
  signInOrganizations(orgId: string): Promise<readonly string[]>;
  /**
   * How the local-storage replica check reads the saved storage settings, when they are kept elsewhere than the one
   * `/services/storage` key. app.ts installs it before the storage container starts, so the start-up log and /health
   * use the same reader; absent, the shared default (`configuredLocalStorageReplicaProblem`).
   */
  storageReplicaProblemReader?: StorageReplicaProblemReader;
  /** The edition's consent and decision pages: never framed, like the sign-in pages (UNFRAMEABLE_PAGE_PATHS). */
  unframeablePaths: string[];
  initialize(
    configurationManagerConfig: ConfigurationManagerConfig,
    appConfig: AppConfig,
  ): Promise<void>;
  /** Routes that read the raw request body (signed webhooks); mounted before body parsing. */
  mountRawRoutes(app: Express): void;
  mountRoutes(app: Express, containers: EditionContainers): void;
  startWorkers(logger: Logger): void;
  /** Extra Markdown sections for `/auth.md`, after the built-in ways in; `origin` is the instance's. */
  authMdSections(origin: string): string[];
  /** After the HTTP server listens. */
  afterListen(logger: Logger, containers: EditionContainers): Promise<void>;
  stop(logger: Logger, containers: EditionContainers): Promise<void>;
  dispose(): Promise<void>;
  /** Janitor tasks the edition runs after the shared ones (`libs/services/janitor/registry.ts`). */
  janitorTasks?(deps: JanitorDeps): JanitorTask[];
  /** Where the janitor reads `dataRetention`; by default the unscoped store. */
  janitorSettingsStore?(deps: JanitorDeps): Promise<Pick<JanitorKv, 'get'>>;
}

export const noopEditionBoot: EditionBoot = {
  topics: [],
  cspSources: { connectSrc: [], scriptSrc: [], frameSrc: [] },
  seatGuard: noopSeatGuard,
  signInGate: noopSignInGate,
  signInOrganizations: (orgId) => Promise.resolve([orgId]),
  unframeablePaths: [],
  initialize: async () => {},
  mountRawRoutes: () => {},
  mountRoutes: () => {},
  startWorkers: () => {},
  authMdSections: () => [],
  afterListen: async () => {},
  stop: async () => {},
  dispose: async () => {},
};
