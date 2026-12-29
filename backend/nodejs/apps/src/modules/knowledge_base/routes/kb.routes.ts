import { Router } from 'express';
import {
  requireChatModelForFiles,
  requireFileSetup,
} from '../../enterprise_search/utils/default-chat-model';
import {
  requireConfirmedStorage,
  setupRequired,
} from '../../configuration_manager/utils/require-confirmed-storage';
import {
  SetupRequiredError,
  SetupKind,
} from '../../../libs/errors/setup-required.error';
import { Container } from 'inversify';
import { AuthMiddleware } from '../../../libs/middlewares/auth.middleware';
import {
  deleteRecord,
  restoreRecord,
  restoreRecords,
  listTrash,
  getRecordById,
  updateRecord,
  getRecordBuffer,
  getRecordDownloadLink,
  downloadRecordWithToken,
  reindexRecord,
  reindexRecordGroup,
  createKnowledgeBase,
  listKnowledgeBases,
  getKnowledgeBase,
  updateKnowledgeBase,
  deleteKnowledgeBase,
  updateKBPermission,
  removeKBPermission,
  createKBPermission,
  listKBPermissions,
  updateFolder,
  deleteFolder,
  uploadRecords,
  createFolder,
  getKnowledgeHubNodes,
  moveRecord,
  getDemoDataStatus,
  setDemoDataPreference,
  setDemoDataWorkspace,
} from '../controllers/kb_controllers';
import {
  PRINCIPAL_DEACTIVATION,
  type PrincipalDeactivationPort,
} from '../../agent-harness/application/principal-deactivation';
import { ValidationMiddleware } from '../../../libs/middlewares/validation.middleware';
import {
  getRecordByIdSchema,
  downloadRecordWithTokenSchema,
  knowledgeHubNodesSchema,
  updateRecordSchema,
  deleteRecordSchema,
  restoreRecordSchema,
  restoreRecordsSchema,
  listTrashSchema,
  reindexRecordGroupSchema,
  createKBSchema,
  getKBSchema,
  updateKBSchema,
  deleteKBSchema,
  createFolderSchema,
  kbPermissionSchema,
  getPermissionsSchema,
  updatePermissionsSchema,
  deletePermissionsSchema,
  updateFolderSchema,
  deleteFolderSchema,
  uploadRecordsSchema,
  listKnowledgeBasesSchema,
  reindexRecordSchema,
  moveRecordSchema,
  demoDataPreferenceSchema,
  demoDataWorkspaceSchema,
} from '../validators/validators';
import { FileProcessingType } from '../../../libs/middlewares/file_processor/fp.constant';
import { extensionToMimeType, getMimeType } from '../../storage/mimetypes/mimetypes';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { savedStorageType } from '../../storage/utils/utils';
import { AppConfig } from '../../tokens_manager/config/config';
import { FileProcessorService } from '../../../libs/middlewares/file_processor/fp.service';
import { KB_UPLOAD_LIMITS, kbUploadAllowlist } from '../constants/kb.constants';
import { getPlatformSettingsFromStore } from '../../configuration_manager/utils/util';
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { RequestHandler, Response, NextFunction } from 'express';
import { validateNoXSSInName, validateNoFormatSpecifiers } from '../../../utils/xss-sanitization';
import { requireScopes } from '../../../libs/middlewares/require-scopes.middleware';
import { OAuthScopeNames } from '../../../libs/enums/oauth-scopes.enum';
import {
  bindPathLogFields,
  guardPathParams,
} from '../../../libs/middlewares/safe-path-params.middleware';
import { allowLongRequest } from '../../agent-harness/transport/read-limits';

export function createKnowledgeBaseRouter(
  container: Container,
): Router {
  const router = Router();
  const appConfig = container.get<AppConfig>('AppConfig');
  const keyValueStoreService = container.get<KeyValueStoreService>(
    'KeyValueStoreService',
  );
  const authMiddleware = container.get<AuthMiddleware>('AuthMiddleware');
  guardPathParams(
    router,
    'kbId',
    'folderId',
    'recordId',
    'recordGroupId',
    'parentType',
    'parentId',
  );
  // folderId, recordGroupId, parentType and parentId are not log context keys: they stay in the error line's params.
  bindPathLogFields(router, { kbId: 'kb_id', recordId: 'record_id' });

  // Helper: resolve current max upload size (bytes) from platform settings
  const resolveMaxUploadSize = async (): Promise<number> => {
    try {
      const settings = await getPlatformSettingsFromStore(keyValueStoreService);
      return settings.fileUploadMaxSizeBytes;
    } catch (_e) {
      // Fallback to default if utility fails
      return KB_UPLOAD_LIMITS.defaultMaxFileSizeBytes;
    }
  };

  // Middleware to validate multipart form data fields for XSS
  // This runs after multer processes the multipart data
  const validateMultipartFormData: RequestHandler = (
    req: AuthenticatedUserRequest,
    _res: Response,
    next: NextFunction,
  ) => {
    try {
      // Validate recordName if present in body
      if (req.body.recordName && typeof req.body.recordName === 'string') {
        validateNoXSSInName(req.body.recordName, 'Record name');
        validateNoFormatSpecifiers(req.body.recordName, 'Record name');
      }

      // Validate folderName if present in body
      if (req.body.folderName && typeof req.body.folderName === 'string') {
        validateNoXSSInName(req.body.folderName, 'Folder name');
        validateNoFormatSpecifiers(req.body.folderName, 'Folder name');
      }

      // Validate kbName if present in body
      if (req.body.kbName && typeof req.body.kbName === 'string') {
        validateNoXSSInName(req.body.kbName, 'Knowledge base name');
        validateNoFormatSpecifiers(req.body.kbName, 'Knowledge base name');
      }

      next();
    } catch (error) {
      next(error);
    }
  };

  // Create per-request dynamic buffer upload processor
  const createDynamicBufferUpload = (opts: {
    fieldName: string;
    allowedMimeTypes: string[];
    maxFilesAllowed: number;
    isMultipleFilesAllowed: boolean;
    strictFileUpload: boolean;
    allowedExtensions?: string[];
    partialUpload?: boolean;
    rejectEmptyFiles?: boolean;
  }): RequestHandler[] => {
    const handler: RequestHandler = async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      // Signed in by now: an upload on a slow link may take longer than an ordinary request (C24).
      allowLongRequest(req);
      try {
        const maxFileSize = await resolveMaxUploadSize();
        const service = new FileProcessorService({
          fieldName: opts.fieldName,
          allowedMimeTypes: opts.allowedMimeTypes,
          maxFilesAllowed: opts.maxFilesAllowed,
          isMultipleFilesAllowed: opts.isMultipleFilesAllowed,
          processingType: FileProcessingType.BUFFER,
          maxFileSize,
          strictFileUpload: opts.strictFileUpload,
          allowedExtensions: opts.allowedExtensions,
          partialUpload: opts.partialUpload,
          rejectEmptyFiles: opts.rejectEmptyFiles,
          resolveMimeType: (ext: string) => getMimeType(ext),
          checkContent: true,
        });
        const upload = service.upload();
        upload(req, res, (err: any) => {
          if (err) return next(err);
          const process = service.processFiles();
          process(req, res, next);
        });
      } catch (_e) {
        next(_e);
      }
    };
    return [handler];
  };

  // create knowledge base
  router.post(
    '/',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_WRITE),
    ValidationMiddleware.validate(createKBSchema),
    createKnowledgeBase(appConfig),
  );

  // get all knowledge base
  router.get(
    '/',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_READ),
    ValidationMiddleware.validate(listKnowledgeBasesSchema),
    listKnowledgeBases(appConfig),
  );

  // Each person's switch for the Acme Corp demo data
  router.get(
    '/demo-data/status',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_READ),
    getDemoDataStatus(appConfig),
  );

  router.put(
    '/demo-data/preference',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_WRITE),
    ValidationMiddleware.validate(demoDataPreferenceSchema),
    setDemoDataPreference(appConfig),
  );

  router.put(
    '/demo-data/workspace',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_WRITE),
    ValidationMiddleware.validate(demoDataWorkspaceSchema),
    setDemoDataWorkspace(appConfig, () =>
      container.isBound(PRINCIPAL_DEACTIVATION)
        ? container.get<PrincipalDeactivationPort>(PRINCIPAL_DEACTIVATION)
        : null,
    ),
  );

  // Knowledge Hub unified browse API - Root
  router.get(
    '/knowledge-hub/nodes',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_READ),
    ValidationMiddleware.validate(knowledgeHubNodesSchema),
    getKnowledgeHubNodes(appConfig),
  );

  // Knowledge Hub unified browse API - Children
  router.get(
    '/knowledge-hub/nodes/:parentType/:parentId',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_READ),
    ValidationMiddleware.validate(knowledgeHubNodesSchema),
    getKnowledgeHubNodes(appConfig),
  );

  // Get a specific record by ID
  router.get(
    '/record/:recordId',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_READ),
    ValidationMiddleware.validate(getRecordByIdSchema),
    getRecordById(appConfig),
  );

  // Update a record
  router.put(
    '/record/:recordId',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_WRITE),
    ...createDynamicBufferUpload({
      fieldName: 'file',
      allowedMimeTypes: Object.values(extensionToMimeType),
      maxFilesAllowed: 1,
      isMultipleFilesAllowed: false,
      strictFileUpload: false,
      rejectEmptyFiles: true,
    }),
    // Validate multipart form data after file processing
    validateMultipartFormData,
    ValidationMiddleware.validate(updateRecordSchema),
    // A new file is indexed like an upload; a rename needs nothing.
    (req, res, next) =>
      (req.body as { fileBuffer?: unknown }).fileBuffer
        ? requireFileSetup(keyValueStoreService)(req, res, next)
        : next(),
    requireChatModelForFiles(keyValueStoreService),
    updateRecord(keyValueStoreService, appConfig),
  );

  // Delete a record by ID (old one also deletes connector record one issue connector record relations not deleted)
  router.delete(
    '/record/:recordId',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_DELETE),
    ValidationMiddleware.validate(deleteRecordSchema),
    deleteRecord(appConfig),
  );

  // Bring a deleted record back from the trash, with what was deleted along with it
  router.post(
    '/record/:recordId/restore',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_DELETE),
    ValidationMiddleware.validate(restoreRecordSchema),
    restoreRecord(appConfig),
  );

  // Restore several deleted records
  router.post(
    '/records/restore',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_DELETE),
    ValidationMiddleware.validate(restoreRecordsSchema),
    restoreRecords(appConfig),
  );

  // Old api for streaming records
  router.get(
    '/stream/record/:recordId',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_READ),
    ValidationMiddleware.validate(getRecordByIdSchema),
    getRecordBuffer(appConfig.connectorBackend),
  );

  // A link the browser saves a record's file from; {url: null} means read it through the stream route above.
  router.get(
    '/record/:recordId/download-link',
    // eslint-disable-next-line @typescript-eslint/unbound-method
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_READ),
    ValidationMiddleware.validate(getRecordByIdSchema),
    getRecordDownloadLink(appConfig, () =>
      savedStorageType(keyValueStoreService),
    ),
  );

  // The local-storage link that route issues. No session: a browser download sends none, and the token is its authority.
  router.get(
    '/record/:recordId/download',
    ValidationMiddleware.validate(downloadRecordWithTokenSchema),
    downloadRecordWithToken(appConfig, keyValueStoreService),
  );

  // reindex a record
  router.post(
    '/reindex/record/:recordId',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_WRITE),
    requireFileSetup(keyValueStoreService),
    ValidationMiddleware.validate(reindexRecordSchema),
    reindexRecord(appConfig),
  );

  // reindex a record group
  router.post(
    '/reindex/record-group/:recordGroupId',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_WRITE),
    requireFileSetup(keyValueStoreService),
    ValidationMiddleware.validate(reindexRecordGroupSchema),
    reindexRecordGroup(appConfig),
  );

  // What an upload needs set up, asked before the person picks a file, so a setup card never costs them an upload.
  // `kind=attachment` is a chat attachment (storage only); `name` lists the files already chosen.
  router.get(
    '/upload-readiness',
    authMiddleware.authenticate.bind(authMiddleware),
    requireScopes(OAuthScopeNames.KB_READ),
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const { kind, name } = req.query;
        const names = [name]
          .flat()
          .filter((n): n is string => typeof n === 'string')
          .slice(0, KB_UPLOAD_LIMITS.maxFilesPerRequest);
        // The gates read the files from the body, as an upload's parser leaves them.
        // No names means the button was pressed before a file was picked: it may be an image or a sheet, so ask for the model now.
        const asked =
          names.length > 0 || kind === 'attachment' ? names : ['file.png'];
        req.body = {
          fileBuffers: asked.map((originalname) => ({ originalname })),
        };
        // A chat attachment's own route asks for storage alone; the model is asked for when the question is sent.
        const gates =
          kind === 'attachment'
            ? [requireConfirmedStorage(keyValueStoreService)]
            : [
                requireFileSetup(keyValueStoreService),
                requireChatModelForFiles(keyValueStoreService),
              ];
        const refusals = await Promise.all(
          gates.map(
            (gate) =>
              new Promise<unknown>((resolve) => {
                void gate(req, res, resolve);
              }),
          ),
        );
        const refused = refusals.filter((r) => r !== undefined);
        if (refused.length === 0) {
          res.status(200).json({ ready: true }).end();
          return;
        }
        if (!refused.every((r) => r instanceof SetupRequiredError)) {
          next(refused.find((r) => !(r instanceof SetupRequiredError)));
          return;
        }
        // One card for everything this upload lacks, not one card per refusal.
        const missing = new Set<SetupKind>();
        for (const r of refused) {
          const kinds = r.publicDetails?.missing;
          if (!Array.isArray(kinds)) continue;
          for (const k of kinds) missing.add(k as SetupKind);
        }
        next(await setupRequired(req, [...missing]));
      } catch (error: unknown) {
        next(error);
      }
    },
  );

  // Limits endpoint for clients to discover constraints
  router.get(
    '/limits',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_READ),
    async (
      _req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        res
          .status(200)
          .json({
            maxFilesPerRequest: KB_UPLOAD_LIMITS.maxFilesPerRequest,
            maxFileSizeBytes: await resolveMaxUploadSize(),
          })
          .end();
      } catch (_e) {
        next(_e);
      }
    },
  );

  // get specific knowledge base
  router.get(
    '/:kbId',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_READ),
    ValidationMiddleware.validate(getKBSchema),
    getKnowledgeBase(appConfig),
  );

  // update specific knowledge base
  router.put(
    '/:kbId',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_WRITE),
    ValidationMiddleware.validate(updateKBSchema),
    updateKnowledgeBase(appConfig),
  );

  // delete specific knowledge base
  router.delete(
    '/:kbId',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_DELETE),
    ValidationMiddleware.validate(deleteKBSchema),
    deleteKnowledgeBase(appConfig),
  );

  // Upload records to KB root or folder (?folderId= optional)
  router.post(
    '/:kbId/upload',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_UPLOAD),
    requireFileSetup(keyValueStoreService),
    // File processing middleware (dynamic max size)
    ...createDynamicBufferUpload({
      fieldName: 'files',
      ...kbUploadAllowlist(extensionToMimeType),
      maxFilesAllowed: KB_UPLOAD_LIMITS.maxFilesPerRequest,
      isMultipleFilesAllowed: true,
      strictFileUpload: true,
      // Reject oversize / unsupported files individually instead of failing the
      // whole batch; rejected files are reported back as per-file failures.
      partialUpload: true,
      rejectEmptyFiles: true,
    }),
    // Validate multipart form data after file processing
    validateMultipartFormData,
    // Validation middleware
    ValidationMiddleware.validate(uploadRecordsSchema),

    requireChatModelForFiles(keyValueStoreService),

    // Upload handler
    uploadRecords(keyValueStoreService, appConfig),
  );

  // Create folder (root or nested via optional folderId query param)
  router.post(
    '/:kbId/folder',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_WRITE),
    ValidationMiddleware.validate(createFolderSchema),
    createFolder(appConfig),
  );

  // Create subfolder (nested via path parameter)
  router.post(
    '/:kbId/folder/:folderId/subfolder',
    // eslint-disable-next-line @typescript-eslint/unbound-method
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_WRITE),
    ValidationMiddleware.validate(createFolderSchema),
    createFolder(appConfig),
  );

  // update folder
  router.put(
    '/:kbId/folder/:folderId',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_WRITE),
    ValidationMiddleware.validate(updateFolderSchema),
    updateFolder(appConfig),
  );

  // delete folder
  router.delete(
    '/:kbId/folder/:folderId',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_DELETE),
    ValidationMiddleware.validate(deleteFolderSchema),
    deleteFolder(appConfig),
  );

  // Create permission
  router.post(
    '/:kbId/permissions',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_WRITE),
    ValidationMiddleware.validate(kbPermissionSchema),
    createKBPermission(appConfig),
  );

  // Get all permissions for KB
  router.get(
    '/:kbId/permissions',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_READ),
    ValidationMiddleware.validate(getPermissionsSchema),
    listKBPermissions(appConfig),
  );

  // Update permission
  router.put(
    '/:kbId/permissions',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_WRITE),
    ValidationMiddleware.validate(updatePermissionsSchema),
    updateKBPermission(appConfig),
  );

  router.delete(
    '/:kbId/permissions',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_DELETE),
    ValidationMiddleware.validate(deletePermissionsSchema),
    removeKBPermission(appConfig),
  );

  // A collection's recently deleted items; the same scope as restore, since it lists what may be restored
  router.get(
    '/:kbId/trash',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_DELETE),
    ValidationMiddleware.validate(listTrashSchema),
    listTrash(appConfig),
  );

  // Move record (file or folder) to another location
  router.put(
    '/:kbId/record/:recordId/move',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.KB_WRITE),
    ValidationMiddleware.validate(moveRecordSchema),
    moveRecord(appConfig),
  );

  return router;
}
