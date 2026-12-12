import { Router, Request, Response, NextFunction } from 'express';
import { Container } from 'inversify';
import { AuthMiddleware } from '../../../libs/middlewares/auth.middleware';
import {
  createAIModelsConfig,
  createGoogleWorkspaceCredentials,
  createSmtpConfig,
  deleteSmtpConfig,
  setSmtpConfigEnabled,
  createStorageConfig,
  getAIModelsConfig,
  getInternalAIModelsConfig,
  getGoogleAuthConfig,
  getGoogleWorkspaceOauthConfig,
  getGoogleWorkspaceCredentials,
  getMicrosoftAuthConfig,
  getSmtpConfig,
  getSmtpConfigStatus,
  getStorageConfig,
  setGoogleAuthConfig,
  setMicrosoftAuthConfig,
  setGoogleWorkspaceOauthConfig,
  deleteGoogleWorkspaceCredentials,
  getGoogleWorkspaceBusinessCredentials,
  getFrontendUrl,
  getDesktopFrontendUrl,
  setFrontendUrl,
  getConnectorPublicUrl,
  setConnectorPublicUrl,
  toggleMetricsCollection,
  getMetricsCollection,
  setMetricsCollectionPushInterval,
  setMetricsCollectionRemoteServer,
  getAvailableModelsByType,
  addAIModelProvider,
  prepareEmbeddingModel,
  streamEmbeddingDownloadProgress,
  updateAIModelProvider,
  deleteAIModelProvider,
  updateDefaultAIModel,
  getAIModelsProviders,
  getModelsByType,
  getAtlassianOauthConfig,
  setAtlassianOauthConfig,
  getOneDriveCredentials,
  getSharePointCredentials,
  setSharePointCredentials,
  setOneDriveCredentials,
  getConnectorConfig,
  getPlatformSettings,
  getJanitorStatus,
  setPlatformSettings,
  getAvailablePlatformFeatureFlags,
  getEffectivePlatformFeatureFlags,
  getSecretRevealStatus,
  getCustomSystemPrompt,
  setCustomSystemPrompt,
  getWebSearchProviders,
  updateWebSearchSettings,
  addWebSearchProvider,
  updateWebSearchProvider,
  deleteWebSearchProvider,
  updateDefaultWebSearchProvider,
  getSlackBotConfigs,
  getInternalSlackBotConfigs,
  createSlackBotConfig,
  updateSlackBotConfig,
  deleteSlackBotConfig,
  getAIModelRegistry,
  getAIModelRegistryCapabilities,
  getAIModelProviderSchema,
  getModelRoles,
  updateModelRoles,
} from '../controller/cm_controller';
import {
  batchAddAIModels,
  discoverAIModels,
  rotateConnectionCredentials,
} from '../controller/ai_models_batch.controller';
import {
  getIdentityPolicy,
  previewIdentityForwarding,
  putIdentityPolicy,
  setConnectionIdentityForwarding,
} from '../controller/ai_gateway_identity.controller';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { ValidationMiddleware } from '../../../libs/middlewares/validation.middleware';
import {
  smtpConfigSchema,
  smtpEnabledSchema,
  aiModelsConfigSchema,
  storageValidationSchema,
  azureAdConfigSchema,
  googleAuthConfigSchema,
  googleWorkspaceConfigSchema,
  platformSettingsSchema,
  urlSchema,
  metricsCollectionPushIntervalSchema,
  metricsCollectionToggleSchema,
  metricsCollectionRemoteServerSchema,
  modelTypeSchema,
  updateDefaultModelSchema,
  deleteProviderSchema,
  addProviderRequestSchema,
  batchAddModelsRequestSchema,
  discoverModelsRequestSchema,
  rotateConnectionCredentialsSchema,
  connectionIdentityForwardingSchema,
  identityPolicySchema,
  identityPreviewSchema,
  updateProviderRequestSchema,
  atlassianCredentialsSchema,
  onedriveCredentialsSchema,
  sharepointCredentialsSchema,
  addWebSearchProviderSchema,
  updateWebSearchSettingsSchema,
  updateWebSearchProviderSchema,
  deleteWebSearchProviderSchema,
  updateDefaultWebSearchProviderSchema,
  createSlackBotConfigSchema,
  updateSlackBotConfigSchema,
  deleteSlackBotConfigSchema,
} from '../validator/validators';
import { FileProcessorFactory } from '../../../libs/middlewares/file_processor/fp.factory';
import { FileProcessingType } from '../../../libs/middlewares/file_processor/fp.constant';

import { userAdminCheck } from '../../user_management/middlewares/userAdminCheck';
import { allowReplaceUnreadable } from '../../../libs/secrets/replaceUnreadable';
import {
  decideSlackLinkRequest,
  inspectSlackLinkRequest,
  listSlackIdentityLinks,
  resolveSlackCaller,
  revokeSlackIdentityLink,
  slackCallerSchema,
  slackLinkDecisionSchema,
  slackLinkRevokeSchema,
  slackLinkTokenSchema,
} from '../slack-identity/slack-identity.controller';
import { slackIdentityLinks } from '../slack-identity/slack-linked-account';
import { TokenScopes } from '../../../libs/enums/token-scopes.enum';
import { requireScopes } from '../../../libs/middlewares/require-scopes.middleware';
import { requireSessionAuth } from '../../../libs/middlewares/require-session-auth.middleware';
import { OAuthScopeNames } from '../../../libs/enums/oauth-scopes.enum';
import { AppConfig } from '../../tokens_manager/config/config';
import {
  AuthenticatedUserRequest,
  AuthenticatedServiceRequest,
} from '../../../libs/middlewares/types';
import { NotFoundError } from '../../../libs/errors/http.errors';
import { ConfigService } from '../services/updateConfig.service';
import {
  AiConfigEventProducer,
  SyncEventProducer,
} from '../services/kafka_events.service';
import { guardPathParams } from '../../../libs/middlewares/safe-path-params.middleware';
import { auditedConfigStore } from '../utils/config-audit';
import {
  ControlPlaneTransaction,
  createDeploymentRevision,
  DeploymentRevision,
} from '../../control-plane';
import { auditedAiModelsSave } from '../utils/ai-models-save';
import { Logger } from '../../../libs/services/logger.service';
import { harnessEdition } from '../../../config';
import {
  createHarnessRollout,
  harnessOrgStops,
} from '../../agent-harness/composition';
import {
  CONTROL_PLANE_DEPLOYMENT_REVISION,
  CONTROL_PLANE_TRANSACTION,
  createControlPlaneTransaction,
} from '../../agent-harness/composition';
import {
  getMcpAccessPolicy,
  listMcpAccessTools,
  putMcpAccessPolicy,
  putMcpAccessPolicySchema,
} from '../../mcp/routes/mcp-access.routes';
import {
  aiModePreviewSchema,
  aiModeUpdateSchema,
  getAiMode,
  previewAiMode,
  updateAiMode,
} from '../../ai_mode/ai-mode.controller';
import { aiModeWriteGuards } from '../../../edition';

export function createConfigurationManagerRouter(container: Container): Router {
  const router = Router();
  // Settings answers depend on who is asking and can carry secrets, so no
  // browser or proxy cache may keep a copy to hand to the next user.
  router.use((_req: Request, res: Response, next: NextFunction) => {
    res.setHeader('Cache-Control', 'no-store');
    next();
  });
  guardPathParams(router, 'providerId');
  // Not audited: for reads and the /internal/ routes, where services save what they own.
  const serviceStore = container.get<KeyValueStoreService>(
    'KeyValueStoreService',
  );
  // An admin route that saves a setting must be given this store: each saved setting is one audit line.
  const adminStore = auditedConfigStore(serviceStore);
  const appConfig = container.get<AppConfig>('AppConfig');
  const syncEventService =
    container.get<SyncEventProducer>('SyncEventProducer');
  const aiConfigEventService = container.get<AiConfigEventProducer>(
    'AiConfigEventProducer',
  );
  const configService = container.get<ConfigService>('ConfigService');
  const authMiddleware = container.get<AuthMiddleware>('AuthMiddleware');
  const controlPlane = container.isBound(CONTROL_PLANE_TRANSACTION)
    ? container.get<ControlPlaneTransaction>(CONTROL_PLANE_TRANSACTION)
    : createControlPlaneTransaction(
        container.isBound('Logger')
          ? container.get<Logger>('Logger')
          : undefined,
      );
  // Every AI-model save is one audited control-plane write that moves the head pins are cached under.
  const saveAiModels = auditedAiModelsSave(
    adminStore,
    controlPlane,
    container.isBound(CONTROL_PLANE_DEPLOYMENT_REVISION)
      ? container.get<DeploymentRevision>(CONTROL_PLANE_DEPLOYMENT_REVISION)
      : createDeploymentRevision(),
  );
  // storage config routes

  /**
   * POST /storageConfig
   * Creates or updates storage configuration in the key-value store
   * Requires authentication
   * @param {Object} req.body.storageConfig - Storage configuration object to store
   * @returns {Object} The stored configuration object
   */
  router.post(
    '/storageConfig',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(storageValidationSchema),
    createStorageConfig(adminStore, appConfig.storage),
  );

  /**
   * GET /storageConfig
   * Retrieves the current storage configuration from key-value store
   * Requires authentication
   * @returns {Object} The stored configuration object or null if not found
   */
  router.get(
    '/storageConfig',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    getStorageConfig(serviceStore),
  );

  router.get(
    '/internal/storageConfig',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    getStorageConfig(serviceStore),
  );

  // SMTP Config Routes
  /**
   * POST /smtpConfig
   * Creates or updates SMTP configuration in the key-value store
   * Requires authentication
   * @param {Object} req.body.smtpConfig - SMTP configuration object to store
   * @returns {Object} The stored configuration object
   */
  router.post(
    '/smtpConfig',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    allowReplaceUnreadable(),
    ValidationMiddleware.validate(smtpConfigSchema),
    createSmtpConfig(
      adminStore,
      appConfig.communicationBackend,
      appConfig.scopedJwtSecret,
    ),
  );

  router.get(
    '/internal/connectors/atlassian/config',
    authMiddleware.scopedTokenValidator(TokenScopes.FETCH_CONFIG),
    (req: AuthenticatedServiceRequest, res: Response, next: NextFunction) => {
      if (!req.tokenPayload) {
        throw new NotFoundError('User not found');
      }
      return getAtlassianOauthConfig(serviceStore, false)(req, res, next);
    },
  );

  router.get(
    '/connectors/atlassian/config',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
      if (!req.user) {
        throw new NotFoundError('User not found');
      }
      return getAtlassianOauthConfig(serviceStore)(req, res, next);
    },
  );

  router.post(
    '/connectors/atlassian/config',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(atlassianCredentialsSchema),
    (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
      if (!req.user) {
        throw new NotFoundError('User not found');
      }
      return setAtlassianOauthConfig(adminStore)(req, res, next);
    },
  );

  router.post(
    '/internal/connectors/atlassian/config',
    authMiddleware.scopedTokenValidator(TokenScopes.FETCH_CONFIG),
    ValidationMiddleware.validate(atlassianCredentialsSchema),
    (req: AuthenticatedServiceRequest, res: Response, next: NextFunction) => {
      if (!req.tokenPayload) {
        throw new NotFoundError('User not found');
      }
      return setAtlassianOauthConfig(serviceStore)(req, res, next);
    },
  );

  router.get(
    '/connectors/onedrive/config',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
      if (!req.user) {
        throw new NotFoundError('User not found');
      }
      return getOneDriveCredentials(serviceStore)(req, res, next);
    },
  );

  router.post(
    '/internal/connectors/onedrive/config',
    authMiddleware.scopedTokenValidator(TokenScopes.FETCH_CONFIG),
    ValidationMiddleware.validate(onedriveCredentialsSchema),
    (req: AuthenticatedServiceRequest, res: Response, next: NextFunction) => {
      if (!req.tokenPayload) {
        throw new NotFoundError('User not found');
      }
      return setOneDriveCredentials(serviceStore)(req, res, next);
    },
  );

  router.get(
    '/connectors/sharepoint/config',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
      if (!req.user) {
        throw new NotFoundError('User not found');
      }
      return getSharePointCredentials(serviceStore)(req, res, next);
    },
  );

  router.post(
    '/internal/connectors/sharepoint/config',
    authMiddleware.scopedTokenValidator(TokenScopes.FETCH_CONFIG),
    ValidationMiddleware.validate(sharepointCredentialsSchema),
    (req: AuthenticatedServiceRequest, res: Response, next: NextFunction) => {
      if (!req.tokenPayload) {
        throw new NotFoundError('User not found');
      }
      return setSharePointCredentials(serviceStore)(req, res, next);
    },
  );

  // Generic internal connector config fetch: /internal/connectors/:connector/config
  router.get(
    '/internal/connectors/:connector/config',
    authMiddleware.scopedTokenValidator(TokenScopes.FETCH_CONFIG),
    (req: AuthenticatedServiceRequest, res: Response, next: NextFunction) => {
      if (!req.tokenPayload) {
        throw new NotFoundError('User not found');
      }
      return getConnectorConfig(serviceStore)(req, res, next);
    },
  );

  router.post(
    '/connectors/sharepoint/config',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(sharepointCredentialsSchema),
    (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
      if (!req.user) {
        throw new NotFoundError('User not found');
      }
      return setSharePointCredentials(adminStore)(req, res, next);
    },
  );

  router.post(
    '/connectors/onedrive/config',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(onedriveCredentialsSchema),
    (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
      if (!req.user) {
        throw new NotFoundError('User not found');
      }
      return setOneDriveCredentials(adminStore)(req, res, next);
    },
  );

  /**
   * GET /smtpConfig
   * Retrieves the current SMTP configuration from key-value store
   * Requires authentication
   * @returns {Object} The stored configuration object or null if not found
   */
  router.get(
    '/smtpConfig',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    getSmtpConfig(serviceStore),
  );

  /**
   * DELETE /smtpConfig
   * Removes the SMTP configuration. Admin only.
   */
  router.delete(
    '/smtpConfig',
    // eslint-disable-next-line @typescript-eslint/unbound-method -- AuthMiddleware binds authenticate in its constructor
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    deleteSmtpConfig(
      adminStore,
      appConfig.communicationBackend,
      appConfig.scopedJwtSecret,
    ),
  );

  /**
   * PUT /smtpConfig/enabled
   * Turns email sending off or back on, keeping the settings. Admin only.
   */
  router.put(
    '/smtpConfig/enabled',
    // eslint-disable-next-line @typescript-eslint/unbound-method -- AuthMiddleware binds authenticate in its constructor
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(smtpEnabledSchema),
    setSmtpConfigEnabled(
      adminStore,
      appConfig.communicationBackend,
      appConfig.scopedJwtSecret,
    ),
  );

  router.get(
    '/internal/smtpConfig',
    authMiddleware.scopedTokenValidator(TokenScopes.FETCH_CONFIG),
    getSmtpConfig(serviceStore, false),
  );

  /**
   * GET /smtpConfig/status
   * Boolean-only SMTP status, no secrets or host/port details — safe for any
   * authenticated org member. Non-admins can invite users but cannot read
   * `/smtpConfig` (admin-gated), so the Users page uses this to decide
   * whether to disable Invite instead of hitting a 403 on the full config.
   */
  router.get(
    '/smtpConfig/status',
    authMiddleware.authenticate,
    getSmtpConfigStatus(serviceStore),
  );

  // auth config routes

  router.get(
    '/authConfig/microsoft',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    getMicrosoftAuthConfig(serviceStore),
  );
  router.get(
    '/internal/authConfig/microsoft',
    authMiddleware.scopedTokenValidator(TokenScopes.FETCH_CONFIG),
    getMicrosoftAuthConfig(serviceStore, false),
  );

  // Settings that decide how people sign in, where sign-in and reset links point and
  // where mail is sent change only from an interactive session.
  router.post(
    '/authConfig/microsoft',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(azureAdConfigSchema),
    setMicrosoftAuthConfig(adminStore),
  );

  router.get(
    '/authConfig/google',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    getGoogleAuthConfig(serviceStore),
  );

  router.get(
    '/internal/authConfig/google',
    authMiddleware.scopedTokenValidator(TokenScopes.FETCH_CONFIG),
    getGoogleAuthConfig(serviceStore, false),
  );
  router.post(
    '/authConfig/google',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(googleAuthConfigSchema),
    setGoogleAuthConfig(adminStore),
  );

  // Platform settings
  router.post(
    '/platform/settings',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    allowReplaceUnreadable(),
    ValidationMiddleware.validate(platformSettingsSchema),
    setPlatformSettings(adminStore, controlPlane),
  );

  router.get(
    '/platform/settings',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    getPlatformSettings(serviceStore),
  );

  router.get(
    '/platform/janitor',
    // eslint-disable-next-line @typescript-eslint/unbound-method -- AuthMiddleware binds authenticate in its constructor
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    getJanitorStatus(serviceStore),
  );

  router.get(
    '/platform/feature-flags/available',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    getAvailablePlatformFeatureFlags(),
  );

  // Effective feature flag values — every authenticated user (not just admins)
  // needs these to decide whether to render flag-gated UI (e.g. MCP).
  router.get(
    '/platform/feature-flags/effective',
    authMiddleware.authenticate,
    getEffectivePlatformFeatureFlags(
      serviceStore,
      createHarnessRollout(
        serviceStore,
        undefined,
        harnessOrgStops(harnessEdition, serviceStore),
      ),
    ),
  );

  router.get(
    '/secretReveal',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    getSecretRevealStatus,
  );

  // Slack Bot configuration
  router.get(
    '/slack-bot',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    getSlackBotConfigs(serviceStore),
  );
  router.get(
    '/internal/slack-bot',
    authMiddleware.scopedTokenValidator(TokenScopes.SLACK_BOT_VERIFY),
    getInternalSlackBotConfigs(serviceStore),
  );

  router.post(
    '/slack-bot',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(createSlackBotConfigSchema),
    createSlackBotConfig(adminStore),
  );

  router.put(
    '/slack-bot/:configId',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(updateSlackBotConfigSchema),
    updateSlackBotConfig(adminStore),
  );

  router.delete(
    '/slack-bot/:configId',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(deleteSlackBotConfigSchema),
    deleteSlackBotConfig(adminStore),
  );

  // Slack identity links (ADR-SLACKID-01): a Slack person acts as the PipesHub account they linked once.
  const links = slackIdentityLinks(serviceStore);
  // eslint-disable-next-line @typescript-eslint/unbound-method -- AuthMiddleware binds authenticate in its constructor, and the route tests match the injected function itself
  const { authenticate } = authMiddleware;
  router.post(
    '/internal/slack-bot/identity',
    authMiddleware.scopedTokenValidator(TokenScopes.SLACK_BOT_VERIFY),
    ValidationMiddleware.validate(slackCallerSchema),
    resolveSlackCaller(serviceStore, links, () => appConfig.frontendUrl),
  );
  router.post(
    '/slack-bot/identity-links/requests/inspect',
    authenticate,
    requireSessionAuth,
    ValidationMiddleware.validate(slackLinkTokenSchema),
    inspectSlackLinkRequest(links),
  );
  router.post(
    '/slack-bot/identity-links/requests/decide',
    authenticate,
    requireSessionAuth,
    ValidationMiddleware.validate(slackLinkDecisionSchema),
    decideSlackLinkRequest(links),
  );
  router.get(
    '/slack-bot/identity-links',
    authenticate,
    userAdminCheck,
    listSlackIdentityLinks(links),
  );
  router.delete(
    '/slack-bot/identity-links/:teamId/:slackUserId',
    authenticate,
    requireSessionAuth,
    userAdminCheck,
    ValidationMiddleware.validate(slackLinkRevokeSchema),
    revokeSlackIdentityLink(links),
  );

  // Custom System Prompt routes
  router.get(
    '/prompts/system',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    getCustomSystemPrompt(serviceStore),
  );

  router.put(
    '/prompts/system',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    setCustomSystemPrompt(adminStore),
  );

  // Google Workspace Config Routes
  /**
   * POST /googleWorkspaceConfig
   * Creates or updates Google Workspace configuration in the key-value store
   * Requires authentication
   * @param {Object} req.body.googleWorkspaceConfig - Google Workspace configuration object to store
   * @returns {Object} The stored configuration object
   */
  router.post(
    '/connectors/googleWorkspaceCredentials',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ...FileProcessorFactory.createJSONUploadProcessor({
      fieldName: 'googleWorkspaceCredentials',
      allowedMimeTypes: ['application/json'],
      maxFilesAllowed: 1,
      isMultipleFilesAllowed: false,
      processingType: FileProcessingType.JSON,
      maxFileSize: 1024 * 1024 * 5,
      strictFileUpload: false,
    }).getMiddleware,
    (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
      if (!req.user) {
        throw new NotFoundError('User not found');
      }
      return createGoogleWorkspaceCredentials(
        adminStore,
        req.user.userId,
        req.user.orgId,
        syncEventService,
      )(req, res, next);
    },
  );

  router.post(
    '/internal/connectors/googleWorkspaceCredentials',
    authMiddleware.scopedTokenValidator(TokenScopes.FETCH_CONFIG),

    ...FileProcessorFactory.createJSONUploadProcessor({
      fieldName: 'googleWorkspaceCredentials',
      allowedMimeTypes: ['application/json'],
      maxFilesAllowed: 1,
      isMultipleFilesAllowed: false,
      processingType: FileProcessingType.JSON,
      maxFileSize: 1024 * 1024 * 5,
      strictFileUpload: false,
    }).getMiddleware,
    (req: AuthenticatedServiceRequest, res: Response, next: NextFunction) => {
      if (!req.tokenPayload) {
        throw new NotFoundError('User not found');
      }
      return createGoogleWorkspaceCredentials(
        serviceStore,
        req.tokenPayload.userId,
        req.tokenPayload.orgId,
        syncEventService,
      )(req, res, next);
    },
  );
  /**
   * GET /googleWorkspaceConfig
   * Retrieves the current Google Workspace configuration from key-value store
   * Requires authentication
   * @returns {Object} The stored configuration object or null if not found
   */
  router.get(
    '/connectors/googleWorkspaceCredentials',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
      if (!req.user) {
        throw new NotFoundError('User not found');
      }
      return getGoogleWorkspaceCredentials(
        serviceStore,
        req.user.userId,
        req.user.orgId,
      )(req, res, next);
    },
  );

  router.get(
    '/internal/connectors/individual/googleWorkspaceCredentials',
    authMiddleware.scopedTokenValidator(TokenScopes.FETCH_CONFIG),
    (req: AuthenticatedServiceRequest, res: Response, next: NextFunction) => {
      if (!req.tokenPayload) {
        throw new NotFoundError('User not found');
      }
      return getGoogleWorkspaceCredentials(
        serviceStore,
        req.tokenPayload.userId,
        req.tokenPayload.orgId,
        false,
      )(req, res, next);
    },
  );
  router.get(
    '/internal/connectors/business/googleWorkspaceCredentials',
    authMiddleware.scopedTokenValidator(TokenScopes.FETCH_CONFIG),
    (req: AuthenticatedServiceRequest, res: Response, next: NextFunction) => {
      if (!req.tokenPayload) {
        throw new NotFoundError('User not found');
      }
      return getGoogleWorkspaceBusinessCredentials(
        serviceStore,
        req.tokenPayload.orgId,
      )(req, res, next);
    },
  );

  router.delete(
    '/internal/connectors/business/googleWorkspaceCredentials',
    authMiddleware.scopedTokenValidator(TokenScopes.FETCH_CONFIG),
    (req: AuthenticatedServiceRequest, res: Response, next: NextFunction) => {
      if (!req.tokenPayload) {
        throw new NotFoundError('User not found');
      }
      return deleteGoogleWorkspaceCredentials(
        serviceStore,
        req.tokenPayload.orgId,
      )(req, res, next);
    },
  );

  router.get(
    '/connectors/googleWorkspaceOauthConfig',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    getGoogleWorkspaceOauthConfig(serviceStore),
  );

  router.post(
    '/connectors/googleWorkspaceOauthConfig',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(googleWorkspaceConfigSchema),
    (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
      if (!req.user) {
        throw new NotFoundError('User not found');
      }
      return setGoogleWorkspaceOauthConfig(
        adminStore,
        syncEventService,
        req.user.orgId,
      )(req, res, next);
    },
  );

  router.get(
    '/internal/connectors/googleWorkspaceOauthConfig',
    authMiddleware.scopedTokenValidator(TokenScopes.FETCH_CONFIG),
    getGoogleWorkspaceOauthConfig(serviceStore, false),
  );

  router.post(
    '/internal/connectors/googleWorkspaceOauthConfig',
    authMiddleware.scopedTokenValidator(TokenScopes.FETCH_CONFIG),
    ValidationMiddleware.validate(googleWorkspaceConfigSchema),
    (req: AuthenticatedServiceRequest, res: Response, next: NextFunction) => {
      if (!req.tokenPayload) {
        throw new NotFoundError('User not found');
      }
      return setGoogleWorkspaceOauthConfig(
        serviceStore,
        syncEventService,
        req.tokenPayload?.orgId,
      )(req, res, next);
    },
  );

  // ai models config routes
  /**
   * POST /aiModelsConfig
   * Creates or updates ai models configuration in the key-value store
   * Requires authentication
   * @param {Object} req.body.aiModelsConfig - Ai models configuration object to store
   * @returns {Object} The stored configuration object
   */
  router.post(
    '/aiModelsConfig',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(aiModelsConfigSchema),
    createAIModelsConfig(
      adminStore,
      aiConfigEventService,
      appConfig,
      saveAiModels,
    ),
  );

  /**
   * GET /aiModelsConfig
   * Retrieves the current ai models configuration from key-value store. Each
   * entry's configuration includes only model, modelFriendlyName, and
   * dimensions when stored. Requires authentication.
   * @returns {Object} The stored configuration object or null if not found
   */
  router.get(
    '/aiModelsConfig',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    getAIModelsConfig(serviceStore),
  );

  router.get(
    '/internal/aiModelsConfig',
    authMiddleware.scopedTokenValidator(TokenScopes.FETCH_CONFIG),
    getInternalAIModelsConfig(serviceStore),
  );

  /**
   * @route GET /api/v1/configurationManager/ai-models/registry
   * @desc Get all registered AI model providers from the Python backend registry
   * @access Private (admin)
   */
  router.get(
    '/ai-models/registry/capabilities',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    getAIModelRegistryCapabilities(appConfig),
  );

  router.get(
    '/ai-models/registry/:providerId/schema',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    getAIModelProviderSchema(appConfig),
  );

  router.get(
    '/ai-models/registry',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    getAIModelRegistry(appConfig),
  );

  /**
   * @route GET /api/v1/configurationManager/ai-models
   * @desc Get all AI models providers
   * @access Private (admin)
   */
  router.get(
    '/ai-models',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    getAIModelsProviders(serviceStore),
  );

  /**
   * @route GET /api/v1/configurationManager/ai-models/roles
   * @desc Get all model role assignments (e.g. indexing role)
   * @access Private (admin)
   * NOTE: Must be registered before /ai-models/:modelType to avoid Express
   * matching "roles" as the :modelType param.
   */
  router.get(
    '/ai-models/roles',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    getModelRoles(serviceStore),
  );

  /**
   * @route PUT /api/v1/configurationManager/ai-models/roles
   * @desc Assign models to named roles (e.g. indexing)
   * @access Private (admin)
   * @body { roles: Record<string, { modelType: string; modelKey: string }> }
   * NOTE: Must be registered before /ai-models/default/:modelType/:modelKey.
   */
  router.put(
    '/ai-models/roles',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    updateModelRoles(adminStore, saveAiModels),
  );

  /**
   * @route GET /api/v1/configurationManager/ai-models/download-progress
   * @desc Server-Sent Events stream of embedding model download progress.
   * @access Private (admin)
   * @query {string} model - Model name being downloaded
   * NOTE: Must be registered before /ai-models/:modelType, otherwise Express
   * matches "download-progress" as the :modelType param and the enum
   * validator on that route rejects it with a 400.
   */
  router.get(
    '/ai-models/download-progress',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    streamEmbeddingDownloadProgress(),
  );

  // Literal paths before /ai-models/:modelType. Express matches the param
  // route first otherwise, and the enum validator rejects the literal segment.
  router.post(
    '/ai-models/discover',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(discoverModelsRequestSchema),
    discoverAIModels(serviceStore, appConfig),
  );

  router.post(
    '/ai-models/providers/batch',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    allowReplaceUnreadable(),
    ValidationMiddleware.validate(batchAddModelsRequestSchema),
    batchAddAIModels(adminStore, aiConfigEventService, appConfig, saveAiModels),
  );

  // The AI mode: a preset over the AI models document, stored in it as `aiMode`.
  // The same function every route uses (bound in AuthMiddleware's constructor): route guards check it by identity.
  // eslint-disable-next-line @typescript-eslint/unbound-method
  const authenticateAiMode = authMiddleware.authenticate;
  router.get(
    '/ai-mode',
    authenticateAiMode,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    getAiMode(serviceStore),
  );

  router.post(
    '/ai-mode/preview',
    authenticateAiMode,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ...aiModeWriteGuards,
    ValidationMiddleware.validate(aiModePreviewSchema),
    previewAiMode(serviceStore),
  );

  router.put(
    '/ai-mode',
    authenticateAiMode,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ...aiModeWriteGuards,
    ValidationMiddleware.validate(aiModeUpdateSchema),
    updateAiMode(adminStore, saveAiModels, aiConfigEventService, appConfig),
  );

  router.put(
    '/ai-models/connections/:connectionId/credentials',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(rotateConnectionCredentialsSchema),
    rotateConnectionCredentials(adminStore, appConfig, saveAiModels),
  );

  // AuthMiddleware binds `authenticate` in its constructor, so passing the
  // reference is safe; the route guard test also needs that exact reference.
  /* eslint-disable @typescript-eslint/unbound-method */
  router.put(
    '/ai-models/connections/:connectionId/identity-forwarding',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(connectionIdentityForwardingSchema),
    setConnectionIdentityForwarding(
      adminStore,
      aiConfigEventService,
      appConfig,
    ),
  );

  // What an admin allows on the org's inbound /mcp endpoint.
  router.get(
    '/mcp/access',
    // eslint-disable-next-line @typescript-eslint/unbound-method -- the route guards compare this exact function, as on every route here
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    getMcpAccessPolicy,
  );

  router.put(
    '/mcp/access',
    // eslint-disable-next-line @typescript-eslint/unbound-method -- the route guards compare this exact function, as on every route here
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(putMcpAccessPolicySchema),
    putMcpAccessPolicy,
  );

  router.get(
    '/mcp/access/tools',
    // eslint-disable-next-line @typescript-eslint/unbound-method -- the route guards compare this exact function, as on every route here
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    listMcpAccessTools,
  );

  router.get(
    '/ai-models/identity-policy',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    getIdentityPolicy(serviceStore),
  );

  router.put(
    '/ai-models/identity-policy',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(identityPolicySchema),
    putIdentityPolicy(adminStore),
  );

  router.post(
    '/ai-models/identity/preview',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    ValidationMiddleware.validate(identityPreviewSchema),
    previewIdentityForwarding(serviceStore, appConfig),
  );
  /* eslint-enable @typescript-eslint/unbound-method */

  /**
   * @route GET /api/v1/configurationManager/ai-models/:modelType
   * @desc Get all AI models of a specific type
   * @access Private (admin)
   * @param {string} modelType - Type of model (llm, embedding, ocr, slm, reasoning, multiModal)
   */

  router.get(
    '/ai-models/:modelType',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    ValidationMiddleware.validate(modelTypeSchema),
    getModelsByType(serviceStore),
  );

  /**
   * @route GET /api/v1/configurationManager/ai-models/available/:modelType
   * @desc Get available models of a specific type in flattened format
   * @access Private
   * @param {string} modelType - Type of model (llm, embedding, ocr, slm, reasoning, multiModal)
   */
  router.get(
    '/ai-models/available/:modelType',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    ValidationMiddleware.validate(modelTypeSchema),
    getAvailableModelsByType(serviceStore),
  );

  router.post(
    '/ai-models/providers',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    allowReplaceUnreadable(),
    ValidationMiddleware.validate(addProviderRequestSchema),
    addAIModelProvider(
      adminStore,
      aiConfigEventService,
      appConfig,
      saveAiModels,
    ),
  );

  /**
   * @route POST /api/v1/configurationManager/ai-models/prepare-model
   * @desc Kick off a non-blocking download/load of a local embedding model
   *       on the embedding server. Returns immediately; poll
   *       /ai-models/download-progress for status.
   * @access Private (admin)
   */
  router.post(
    '/ai-models/prepare-model',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    prepareEmbeddingModel(),
  );

  /**
   * @route PUT /api/v1/configurationManager/ai-models/providers/:modelType/:modelKey
   * @desc Update an AI model provider
   * @access Private (admin)
   * @param {string} modelType - Type of model (llm, embedding, ocr, slm, reasoning, multiModal)
   * @param {string} modelKey - Unique key for the model configuration
   */
  router.put(
    '/ai-models/providers/:modelType/:modelKey',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(updateProviderRequestSchema),
    updateAIModelProvider(
      adminStore,
      aiConfigEventService,
      appConfig,
      saveAiModels,
    ),
  );

  /**
   * @route DELETE /api/v1/configurationManager/ai-models/providers/:modelType/:modelKey
   * @desc Delete an AI model provider
   * @access Private (admin)
   * @param {string} modelType - Type of model (llm, embedding, ocr, slm, reasoning, multiModal)
   * @param {string} modelKey - Unique key for the model configuration
   */
  router.delete(
    '/ai-models/providers/:modelType/:modelKey',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(deleteProviderSchema),
    deleteAIModelProvider(
      adminStore,
      aiConfigEventService,
      appConfig,
      saveAiModels,
    ),
  );

  /**
   * @route PUT /api/v1/configurationManager/ai-models/default/:modelType/:modelKey
   * @desc Update the default AI model
   * @access Private (admin)
   * @param {string} modelType - Type of model (llm, embedding, ocr, slm, reasoning, multiModal)
   * @param {string} modelKey - Unique key for the model configuration
   */
  router.put(
    '/ai-models/default/:modelType/:modelKey',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(updateDefaultModelSchema),
    updateDefaultAIModel(
      adminStore,
      aiConfigEventService,
      appConfig,
      saveAiModels,
    ),
  );

  // Web Search provider routes
  /**
   * @route GET /api/v1/configurationManager/web-search
   * @desc Get all web search providers
   * @access Private
   */
  router.get(
    '/web-search',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    getWebSearchProviders(serviceStore),
  );

  /**
   * @route PUT /api/v1/configurationManager/web-search/settings
   * @desc Update web search settings
   * @access Private
   */
  router.put(
    '/web-search/settings',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(updateWebSearchSettingsSchema),
    updateWebSearchSettings(adminStore),
  );

  /**
   * @route POST /api/v1/configurationManager/web-search/providers
   * @desc Add a new web search provider
   * @access Private
   */
  router.post(
    '/web-search/providers',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(addWebSearchProviderSchema),
    addWebSearchProvider(adminStore, appConfig),
  );

  /**
   * @route PUT /api/v1/configurationManager/web-search/providers/:providerKey
   * @desc Update a web search provider
   * @access Private
   * @param {string} providerKey - Unique key for the provider configuration
   */
  router.put(
    '/web-search/providers/:providerKey',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(updateWebSearchProviderSchema),
    updateWebSearchProvider(adminStore, appConfig),
  );

  /**
   * @route DELETE /api/v1/configurationManager/web-search/providers/:providerKey
   * @desc Delete a web search provider
   * @access Private
   * @param {string} providerKey - Unique key for the provider configuration
   */
  router.delete(
    '/web-search/providers/:providerKey',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(deleteWebSearchProviderSchema),
    deleteWebSearchProvider(adminStore, appConfig),
  );

  /**
   * @route PUT /api/v1/configurationManager/web-search/default/:providerKey
   * @desc Update the default web search provider
   * @access Private
   * @param {string} providerKey - Unique key for the provider configuration
   */
  router.put(
    '/web-search/default/:providerKey',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(updateDefaultWebSearchProviderSchema),
    updateDefaultWebSearchProvider(adminStore, appConfig),
  );

  router.get(
    '/frontendPublicUrl',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    getFrontendUrl(serviceStore),
  );

  // The only unauthenticated route in this router: the desktop app calls it
  // from the sign-in screen before any session exists. Do not put router-wide
  // auth in front of it.
  router.get('/public/desktopFrontendUrl', getDesktopFrontendUrl(serviceStore));

  router.post(
    '/frontendPublicUrl',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(urlSchema),
    setFrontendUrl(adminStore, appConfig.scopedJwtSecret, configService),
  );

  router.get(
    '/connectorPublicUrl',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    getConnectorPublicUrl(serviceStore),
  );

  router.post(
    '/connectorPublicUrl',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(urlSchema),
    setConnectorPublicUrl(adminStore, syncEventService),
  );

  // metrics collection routes
  router.put(
    '/metricsCollection/toggle',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(metricsCollectionToggleSchema),
    toggleMetricsCollection(adminStore),
  );

  router.post(
    '/internal/metricsCollection/toggle',
    authMiddleware.scopedTokenValidator(TokenScopes.FETCH_CONFIG),
    ValidationMiddleware.validate(metricsCollectionToggleSchema),
    toggleMetricsCollection(serviceStore),
  );

  router.get(
    '/metricsCollection',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    getMetricsCollection(serviceStore),
  );

  router.patch(
    '/metricsCollection/pushInterval',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(metricsCollectionPushIntervalSchema),
    setMetricsCollectionPushInterval(adminStore),
  );

  router.patch(
    '/metricsCollection/serverUrl',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(metricsCollectionRemoteServerSchema),
    setMetricsCollectionRemoteServer(adminStore),
  );

  return router;
}
