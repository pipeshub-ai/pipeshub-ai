import express, { Router, Request, Response, NextFunction } from 'express';
import { Container } from 'inversify';
import { ValidationMiddleware } from '../../../libs/middlewares/validation.middleware';
import { AuthMiddleware } from '../../../libs/middlewares/auth.middleware';
import { AuthenticatedServiceRequest } from '../../../libs/middlewares/types';
import { extensionToMimeType } from '../mimetypes/mimetypes';
import {
  UploadNewSchema,
  DocumentIdParams,
  DocumentInfoParams,
  GetBufferSchema,
  CreateDocumentSchema,
  UploadNextVersionSchema,
  RollBackToPreviousVersionSchema,
  DirectUploadSchema,
  DocumentIdParamsWithVersion,
  PurgeConversationParams,
  PurgeDocumentParams,
  PurgeVirtualRecordParams,
  MoveTreeSchema,
  ConnectorIdParams,
  ConnectorVirtualRecordsSchema,
  ConnectorDocumentsSchema,
  RelocateVirtualRecordsSchema,
  MissingDocumentsSchema,
  FlatRecordDocumentsQuery,
  PresignArtifactsSchema,
  ArtifactReadUrlsSchema,
  ArtifactFileParams,
  PurgeArtifactSetSchema,
  ListArtifactSetsSchema,
  PresignPaidResultsSchema,
  PaidResultFileParams,
  ListPaidResultsSchema,
  DeletePaidResultsSchema,
  DeleteIfMatchPaidResultsSchema,
  PurgeCutoffPaidResultsSchema,
  PurgePaidResultsSchema,
  PurgeBatchPaidResultsSchema,
  PurgeOrgPaidResultsSchema,
  UploadsPageSchema,
} from '../validators/validators';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { FileProcessorFactory } from '../../../libs/middlewares/file_processor/fp.factory';
import { FileProcessorService } from '../../../libs/middlewares/file_processor/fp.service';
import { FileProcessingType } from '../../../libs/middlewares/file_processor/fp.constant';
import { TokenScopes } from '../../../libs/enums/token-scopes.enum';
import { StorageController } from '../controllers/storage.controller';
import type { StorageControllerFactory } from '../container/storage.container';
import { NotFoundError } from '../../../libs/errors/http.errors';
import { AppConfig, loadAppConfig } from '../../tokens_manager/config/config';
import { DefaultStorageConfig } from '../../tokens_manager/services/cm.service';
import {
  checkInternalUploadLimit,
  internalUploadMaxBytes,
  OWN_CONTENT_MAX_BYTES,
} from '../utils/internal-upload-limit';
import { orgHarnessOn } from '../../agent-harness/config';
import {
  ARTIFACT_FILE_MAX_BYTES,
  BUFFER_WRITE_MAX_BYTES,
  PAID_RESULT_FILE_MAX_BYTES,
} from '../constants/constants';
import { addIngestUploadRoutes } from './ingest-uploads.routes';

// Service-token routes only. Storage scopes by org, not by record ACL, so a user
// token must never reach these handlers; users go through /api/v1/knowledgeBase.
export function createStorageRouter(container: Container): Router {
  const router = Router();
  const keyValueStoreService = container.get<KeyValueStoreService>(
    'KeyValueStoreService',
  );
  let storageController = container.get<StorageController>('StorageController');
  const authMiddleware = container.get<AuthMiddleware>('AuthMiddleware');
  storageController.watchStorageType(keyValueStoreService);

  addIngestUploadRoutes(router, container, () => storageController);

  // J-26: a bad HARNESS_INPUT_MAX_MB stops the app at start, not at a run's first large input.
  checkInternalUploadLimit();

  router.post(
    '/internal/upload',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    async (req: AuthenticatedServiceRequest, res: Response, next: NextFunction) => {
      try {
        const orgId: unknown = req.tokenPayload?.orgId;
        const maxFileSize = internalUploadMaxBytes(
          // The same limit as the user-facing KB upload route.
          await storageController.uploadSizeLimitBytes(req),
          await orgHarnessOn(typeof orgId === 'string' ? orgId : null),
          process.env,
          req.query.content === 'own',
        );
        const service = new FileProcessorService({
          fieldName: 'file',
          allowedMimeTypes: Object.values(extensionToMimeType),
          maxFilesAllowed: 1,
          isMultipleFilesAllowed: false,
          processingType: FileProcessingType.BUFFER,
          maxFileSize,
          strictFileUpload: true,
          memoryBudget: false,
        });
        const upload = service.upload();
        upload(req, res, (err: any) => {
          if (err) return next(err);
          service.processFiles()(req, res, next);
        });
      } catch (error) {
        next(error);
      }
    },
    ValidationMiddleware.validate(UploadNewSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await storageController.uploadDocument(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  // Create a document placeholder and then client can upload the
  // document to the placeholder documentPath via direct upload api
  // provided by storage vendors

  router.post(
    '/internal/placeholder',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(CreateDocumentSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        return await storageController.createPlaceholderDocument(
          req,
          res,
          next,
        );
      } catch (error) {
        next(error);
      }
    },
  );

  // Artifact sets: one document per content revision of a virtual record,
  // holding many files. Registered ahead of /internal/:documentId, which would
  // otherwise take "artifacts" for a document id.
  router.post(
    '/internal/artifacts/presign',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(PresignArtifactsSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await storageController.presignArtifactSet(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.get(
    '/internal/artifacts',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(ListArtifactSetsSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await storageController.listArtifactSets(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.post(
    '/internal/artifacts/:documentId/read-urls',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(ArtifactReadUrlsSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await storageController.getArtifactReadUrls(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.put(
    '/internal/artifacts/:documentId/files/*',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    // The path is checked before the body is read.
    ValidationMiddleware.validate(ArtifactFileParams),
    express.raw({ type: () => true, limit: ARTIFACT_FILE_MAX_BYTES }),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await storageController.putArtifactFile(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.get(
    '/internal/artifacts/:documentId/files/*',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(ArtifactFileParams),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await storageController.getArtifactFile(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.delete(
    '/internal/artifacts/:documentId',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(PurgeArtifactSetSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await storageController.purgeArtifactSet(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  // Paid-result cache: model outputs filed per (org, record). Registered ahead of
  // /internal/:documentId, which would otherwise take "paid-results" for a document id.
  router.post(
    '/internal/paid-results/presign',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(PresignPaidResultsSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await storageController.presignPaidResults(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.delete(
    '/internal/paid-results/org',
    // Express matches paths case-insensitively: `/Org` is a record id, never the whole-org purge, so only the exact
    // spelling reaches this route and any other falls through to the record route.
    (req: Request, _res: Response, next: NextFunction): void => {
      if (req.path.replace(/\/$/, '') === '/internal/paid-results/org') {
        next();
      } else {
        next('route');
      }
    },
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(PurgeOrgPaidResultsSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await storageController.purgePaidResultsOfOrg(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.put(
    '/internal/paid-results/:recordId/files/*',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(PaidResultFileParams),
    express.raw({ type: () => true, limit: PAID_RESULT_FILE_MAX_BYTES }),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await storageController.putPaidResultFile(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.get(
    '/internal/paid-results/:recordId/files/*',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(PaidResultFileParams),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await storageController.getPaidResultFile(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.post(
    '/internal/paid-results/:recordId/delete',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(DeletePaidResultsSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await storageController.deletePaidResults(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.post(
    '/internal/paid-results/:recordId/delete-if-match',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(DeleteIfMatchPaidResultsSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await storageController.deletePaidResultsIfMatch(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.get(
    '/internal/paid-results/:recordId',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(ListPaidResultsSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await storageController.listPaidResults(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.post(
    '/internal/paid-results/:recordId/purge-cutoff',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(PurgeCutoffPaidResultsSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await storageController.paidResultsPurgeCutoff(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  // Registered ahead of the per-record routes: "purge-batch" is also a well-formed record id.
  router.post(
    '/internal/paid-results/purge-batch',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(PurgeBatchPaidResultsSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await storageController.purgePaidResultsBatch(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.delete(
    '/internal/paid-results/:recordId',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(PurgePaidResultsSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await storageController.purgePaidResultsOfRecord(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.get(
    '/internal/:documentId',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(DocumentInfoParams),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        return await storageController.getDocumentById(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.delete(
    '/internal/:documentId/',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(DocumentIdParams),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        return await storageController.deleteDocumentById(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.post(
    '/internal/:documentId/retire',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(PurgeDocumentParams),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await storageController.retireDocumentById(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.delete(
    '/internal/:documentId/purge',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(PurgeDocumentParams),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await storageController.purgeDocumentById(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.delete(
    '/internal/conversations/:conversationId/purge',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(PurgeConversationParams),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await storageController.purgeConversationDocuments(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.delete(
    '/internal/records/:virtualRecordId/purge',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(PurgeVirtualRecordParams),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await storageController.purgeVirtualRecordDocuments(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.get(
    '/internal/records/flat-documents',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(FlatRecordDocumentsQuery),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await storageController.listFlatRecordDocuments(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.get(
    '/internal/records/:virtualRecordId/documents',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(PurgeVirtualRecordParams),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await storageController.listVirtualRecordDocuments(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.post(
    '/internal/move-tree',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(MoveTreeSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        return await storageController.moveTree(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.post(
    '/internal/records/relocate',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(RelocateVirtualRecordsSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        return await storageController.relocateVirtualRecords(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.get(
    '/internal/connector/:connectorId/virtual-records',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(ConnectorVirtualRecordsSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        return await storageController.listConnectorVirtualRecords(
          req,
          res,
          next,
        );
      } catch (error) {
        next(error);
      }
    },
  );

  router.get(
    '/internal/connector/:connectorId/documents',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(ConnectorDocumentsSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await storageController.listConnectorDocuments(req, res, next);
        return;
      } catch (error) {
        next(error);
      }
    },
  );

  router.delete(
    '/internal/connector/:connectorId',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(ConnectorIdParams),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        return await storageController.deleteByConnector(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.post(
    '/internal/missing',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(MissingDocumentsSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await storageController.findMissingDocuments(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.get(
    '/internal/uploads/page',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(UploadsPageSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await storageController.pageUploads(req, res, next);
        return;
      } catch (error) {
        next(error);
      }
    },
  );

  router.get(
    '/internal/:documentId/download',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(DocumentIdParamsWithVersion),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        return await storageController.downloadDocument(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  // Document Operations Routes
  router.get(
    '/internal/:documentId/buffer',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(GetBufferSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        return await storageController.getDocumentBuffer(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.put(
    '/internal/:documentId/buffer',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ...FileProcessorFactory.createBufferUploadProcessor({
      fieldName: 'file',
      allowedMimeTypes: Object.values(extensionToMimeType),
      maxFilesAllowed: 1,
      isMultipleFilesAllowed: false,
      processingType: FileProcessingType.BUFFER,
      maxFileSize: BUFFER_WRITE_MAX_BYTES,
      strictFileUpload: true,
      memoryBudget: false,
    }).getMiddleware,
    ValidationMiddleware.validate(DocumentIdParams),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        return await storageController.createDocumentBuffer(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );
  // Version Control Routes
  router.post(
    '/internal/:documentId/uploadNextVersion',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    async (req: AuthenticatedServiceRequest, res: Response, next: NextFunction) => {
      try {
        // A version is PipesHub's own content, or a person's file the knowledge base route has already measured.
        const maxFileSize = Math.max(
          await storageController.uploadSizeLimitBytes(req),
          OWN_CONTENT_MAX_BYTES,
        );
        const service = new FileProcessorService({
          fieldName: 'file',
          allowedMimeTypes: Object.values(extensionToMimeType),
          maxFilesAllowed: 1,
          isMultipleFilesAllowed: false,
          processingType: FileProcessingType.BUFFER,
          maxFileSize,
          strictFileUpload: true,
          memoryBudget: false,
        });
        const upload = service.upload();
        upload(req, res, (err: any) => {
          if (err) return next(err);
          service.processFiles()(req, res, next);
        });
      } catch (error) {
        next(error);
      }
    },
    ValidationMiddleware.validate(UploadNextVersionSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        return await storageController.uploadNextVersionDocument(
          req,
          res,
          next,
        );
      } catch (error) {
        next(error);
      }
    },
  );

  // Rollback to previous version
  router.post(
    '/internal/:documentId/rollBack',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(RollBackToPreviousVersionSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        return await storageController.rollBackToPreviousVersion(
          req,
          res,
          next,
        );
      } catch (error) {
        next(error);
      }
    },
  );

  router.post(
    '/internal/:documentId/abortDirectUpload',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    // Params and headers only: the caller sends no body, unlike the upload routes.
    ValidationMiddleware.validate(DirectUploadSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        return await storageController.abortDirectUpload(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.post(
    '/internal/:documentId/abandonUnstored',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(DirectUploadSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await storageController.abandonUnstored(req, res, next);
        return;
      } catch (error) {
        next(error);
      }
    },
  );

  router.post(
    '/internal/:documentId/directUpload',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(DirectUploadSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        return await storageController.uploadDirectDocument(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.get(
    '/internal/:documentId/isModified',
    authMiddleware.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(DocumentIdParams),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        return await storageController.documentDiffChecker(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.post(
    '/updateAppConfig',
    authMiddleware.scopedTokenValidator(TokenScopes.FETCH_CONFIG),
    async (
      _req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const updatedConfig: AppConfig = await loadAppConfig();
        const storageConfig = updatedConfig.storage;

        container
          .rebind<DefaultStorageConfig>('StorageConfig')
          .toDynamicValue(() => storageConfig);

        const controllerFactory = container.get<StorageControllerFactory>(
          'StorageControllerFactory',
        );
        container
          .rebind<StorageController>('StorageController')
          .toDynamicValue(() =>
            controllerFactory(storageConfig, updatedConfig),
          );
        // The handlers above hold this variable, so the new configuration
        // reaches them only through it.
        storageController = controllerFactory(storageConfig, updatedConfig);
        res.status(200).json({
          message: 'Storage configuration updated successfully',
        });
        return;
      } catch (error) {
        next(error);
      }
    },
  );

  // Without this, a removed user route (e.g. GET /:documentId/download) falls
  // through to the SPA fallback and answers 200 with the HTML shell.
  router.use((_req: Request, _res: Response, next: NextFunction) => {
    next(new NotFoundError('Not found'));
  });

  return router;
}
