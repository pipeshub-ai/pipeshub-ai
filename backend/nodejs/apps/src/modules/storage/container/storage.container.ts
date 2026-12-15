import { Container } from 'inversify';
import { Logger } from '../../../libs/services/logger.service';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { ConfigurationManagerConfig } from '../../configuration_manager/config/config';
import { AuthTokenService } from '../../../libs/services/authtoken.service';
import { AuthMiddleware } from '../../../libs/middlewares/auth.middleware';
import { AppConfig } from '../../tokens_manager/config/config';
import { DefaultStorageConfig } from '../../tokens_manager/services/cm.service';
import { StorageController } from '../controllers/storage.controller';
import {
  configuredLocalStorageReplicaProblem,
  localStorageIsShared,
} from '../utils/replicas';

/** Builds the controller the storage routes serve, for the given configuration. */
export type StorageControllerFactory = (
  storageConfig: DefaultStorageConfig,
  appConfig: AppConfig,
) => StorageController;

const loggerConfig = {
  service: 'Storage service',
};

export class StorageContainer {
  private static instance: Container;
  private static logger: Logger = Logger.getInstance(loggerConfig);

  static async initialize(
    configurationManagerConfig: ConfigurationManagerConfig,
    appConfig: AppConfig,
  ): Promise<Container> {
    const container = new Container();
    container
      .bind<ConfigurationManagerConfig>('ConfigurationManagerConfig')
      .toConstantValue(configurationManagerConfig);

    // Initialize and bind services
    await this.initializeServices(container, appConfig);

    this.instance = container;
    return container;
  }

  protected static async initializeServices(
    container: Container,
    appConfig: AppConfig,
  ): Promise<void> {
    try {
      const keyValueStoreService = KeyValueStoreService.getInstance(
        container.get<ConfigurationManagerConfig>('ConfigurationManagerConfig'),
      );

      await keyValueStoreService.connect();
      container
        .bind<KeyValueStoreService>('KeyValueStoreService')
        .toConstantValue(keyValueStoreService);
      this.logger.info('Storage services initialized successfully');
      await this.warnIfLocalStorageIsSplitAcrossReplicas(keyValueStoreService);

      const authTokenService = new AuthTokenService(
        appConfig.jwtSecret,
        appConfig.scopedJwtSecret,
      );
      const authMiddleware = new AuthMiddleware(
        Logger.getInstance(loggerConfig),
        authTokenService,
      );
      container
        .bind<AuthMiddleware>('AuthMiddleware')
        .toConstantValue(authMiddleware);
      const storageConfig = appConfig.storage;
      container
        .bind<DefaultStorageConfig>('StorageConfig')
        .toDynamicValue(() => storageConfig) // Always fetch latest reference
        .inTransientScope();

      const controllerFactory: StorageControllerFactory = (
        config,
        latestAppConfig,
      ) =>
        this.createStorageController(
          container,
          config,
          keyValueStoreService,
          latestAppConfig,
        );
      container
        .bind<StorageControllerFactory>('StorageControllerFactory')
        .toConstantValue(controllerFactory);
      container
        .bind<StorageController>('StorageController')
        .toDynamicValue(() => controllerFactory(storageConfig, appConfig));
    } catch (error) {
      this.logger.error('Failed to initialize storage services', {
        error: error instanceof Error ? error.message : 'Unknown error',
      });
      throw error;
    }
  }

  /**
   * Extension point: a subclass returns its own StorageController (a subclass
   * of it) here, and may bind what that controller needs on the container.
   */
  protected static createStorageController(
    _container: Container,
    storageConfig: DefaultStorageConfig,
    keyValueStoreService: KeyValueStoreService,
    appConfig: AppConfig,
  ): StorageController {
    return new StorageController(
      storageConfig,
      Logger.getInstance(loggerConfig),
      keyValueStoreService,
      appConfig.scopedJwtSecret,
    );
  }

  /**
   * Logged at every start while the deployment is in that state (see /health warnings too): an error while the
   * replicas keep separate files, a warning while they share one folder (allowed; only folder moves are uncoordinated).
   */
  static async warnIfLocalStorageIsSplitAcrossReplicas(
    keyValueStoreService: KeyValueStoreService,
  ): Promise<void> {
    try {
      const problem =
        await configuredLocalStorageReplicaProblem(keyValueStoreService);
      if (!problem) return;
      if (localStorageIsShared()) this.logger.warn(problem);
      else this.logger.error(problem);
    } catch (error) {
      this.logger.warn(
        'Could not read the storage configuration for the replica check',
        {
          error: error instanceof Error ? error.message : String(error),
        },
      );
    }
  }

  static getInstance(): Container {
    if (!this.instance) {
      throw new Error('Service container not initialized');
    }
    return this.instance;
  }
  static async dispose(): Promise<void> {
    try {
      if (!this.instance) {
        this.logger?.info(
          'Storage container already disposed or not initialized',
        );
        return;
      }

      // Get only services that need to be disconnected
      const keyValueStoreService = this.instance.isBound('KeyValueStoreService')
        ? this.instance.get<KeyValueStoreService>('KeyValueStoreService')
        : null;

      // Disconnect with timeout
      if (
        keyValueStoreService &&
        typeof keyValueStoreService.disconnect === 'function'
      ) {
        try {
          const disconnectPromise = keyValueStoreService.disconnect();
          await Promise.race([
            disconnectPromise,
            new Promise((resolve) => setTimeout(resolve, 2000)), // 2-second timeout
          ]);
        } catch (error) {
          this.logger?.error('Error disconnecting KeyValueStoreService', {
            error: error instanceof Error ? error.message : 'Unknown error',
          });
        }
      }

      this.logger?.info('All Storage services disconnected successfully');
    } catch (error) {
      this.logger?.error('Error in dispose', { error });
    } finally {
      // Always clear the instance reference to prevent memory leaks
      this.instance = null!;
    }
  }
}
