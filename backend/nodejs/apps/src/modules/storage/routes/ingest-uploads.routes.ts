import { NextFunction, Request, Response, Router } from 'express';
import { Container } from 'inversify';
import { TokenScopes } from '../../../libs/enums/token-scopes.enum';
import { AuthMiddleware } from '../../../libs/middlewares/auth.middleware';
import { ValidationMiddleware } from '../../../libs/middlewares/validation.middleware';
import { AuthenticatedServiceRequest } from '../../../libs/middlewares/types';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { DefaultStorageConfig } from '../../tokens_manager/services/cm.service';
import { IngestUploadsController } from '../controllers/ingest-uploads.controller';
import { StorageController } from '../controllers/storage.controller';
import {
  CompleteUploadSchema,
  DeleteUploadSchema,
  LocalUploadSchema,
  SignUploadSchema,
} from '../validators/ingest-uploads.validators';

/** Added to the storage router, ahead of its `/internal/:documentId` routes. */
export function addIngestUploadRoutes(
  router: Router,
  container: Container,
  storage: () => StorageController,
): void {
  const auth = container.get<AuthMiddleware>('AuthMiddleware');
  const uploads = new IngestUploadsController(
    storage,
    container.get<KeyValueStoreService>('KeyValueStoreService'),
    () => container.get<DefaultStorageConfig>('StorageConfig'),
  );
  const handle =
    (run: (req: AuthenticatedServiceRequest, res: Response) => Promise<void>) =>
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await run(req, res);
      } catch (error) {
        next(error);
      }
    };

  router.post(
    '/internal/ingest-uploads/sign',
    auth.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(SignUploadSchema),
    handle((req, res) => uploads.sign(req, res)),
  );
  router.post(
    '/internal/ingest-uploads/complete',
    auth.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(CompleteUploadSchema),
    handle((req, res) => uploads.complete(req, res)),
  );
  router.post(
    '/internal/ingest-uploads/delete',
    auth.scopedTokenValidator(TokenScopes.STORAGE_TOKEN),
    ValidationMiddleware.validate(DeleteUploadSchema),
    handle((req, res) => uploads.delete(req, res)),
  );
  // The signed link for local storage: its token is the only credential.
  router.put(
    '/ingest-uploads/local',
    ValidationMiddleware.validate(LocalUploadSchema),
    handle((req: Request, res) => uploads.receive(req, res)),
  );
}
