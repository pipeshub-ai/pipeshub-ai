/**
 * Skills Routes
 *
 * Personal Settings > Skills gateway — a thin, auth/scope-gated proxy in
 * front of the Python query service's `/api/v1/skills` router (see
 * `skills.controller.ts` for the forwarding logic). Mirrors the
 * enterprise_search `agents` router's structure (auth + `requireScopes` +
 * per-route handler), not the connector-facing `toolsets` router.
 *
 * @module skills/routes
 */

import { Router } from 'express';
import multer from 'multer';
import { z } from 'zod';
import { Container } from 'inversify';
import { LargePayloadError } from '../../../libs/errors/http.errors';
import {
  createMulter,
  requestDiskStorage,
} from '../../../libs/utils/multer.utils';

import { AuthMiddleware } from '../../../libs/middlewares/auth.middleware';
import { requireScopes } from '../../../libs/middlewares/require-scopes.middleware';
import { ValidationMiddleware } from '../../../libs/middlewares/validation.middleware';
import {
  createSkillCreateWithFilesRateLimiter,
  createSkillFileUploadRateLimiter,
  createSkillsImportRateLimiter,
} from '../../../libs/middlewares/rate-limit.middleware';
import { OAuthScopeNames } from '../../../libs/enums/oauth-scopes.enum';
import { Logger } from '../../../libs/services/logger.service';
import { AppConfig } from '../../tokens_manager/config/config';
import {
  listSkills,
  getSkillCategories,
  searchSkills,
  getSkill,
  createSkill,
  createSkillWithFiles,
  updateSkill,
  patchSkillBody,
  deprecateSkill,
  renameSkill,
  disableSkill,
  enableSkill,
  getSkillUsage,
  deleteSkill,
  listSkillVersions,
  getSkillVersion,
  rollbackSkill,
  getCommandProvenance,
  publishCommand,
  transferSkills,
  getSkillResource,
  writeSkillResource,
  uploadSkillResourceFile,
  removeSkillResource,
  getPendingSkillCandidates,
  approveSkillCandidate,
  rejectSkillCandidate,
  previewNpmSkillImport,
  previewUrlSkillImport,
  previewUploadSkillImport,
  finalizeSkillImport,
  saveNpmSkillImport,
  saveUrlSkillImport,
  saveUploadSkillImport,
  exportSkill,
  decideSkillCandidateThroughWorkflow,
  type CandidateWorkflowFactory,
} from '../controller/skills.controller';
import { CONTROL_PLANE_APPROVALS_FACTORY } from '../../agent-harness/composition';
import type { Request, RequestHandler } from 'express';
import { guardPathParams } from '../../../libs/middlewares/safe-path-params.middleware';

// A skill import archive is markdown and scripts, and at most a few document
// templates — mirrors the npm-tarball/URL-archive ceiling enforced server-side in
// `package_importer.py` (`_MAX_ARCHIVE_BYTES`).
const SKILL_UPLOAD_MAX_BYTES = 50 * 1024 * 1024;
// One skill file — mirrors `MAX_RESOURCE_FILE_BYTES` in Python's skill validator.
const SKILL_FILE_MAX_BYTES = 25 * 1024 * 1024;
// A new skill's files, sent with it: at most the files a skill holds beside SKILL.md (Python's
// `MAX_RESOURCE_FILES`, 499) and one to spare: past that the skills service answers 400 itself.
const SKILL_CREATE_MAX_FILES = 500;
// The skill's files are at most 50 MiB together, SKILL.md included; the rest is the fields and multipart framing.
const SKILL_CREATE_MAX_REQUEST_BYTES = 66 * 1024 * 1024;
// `payload` holds the SKILL.md body (up to 200,000 characters, Python's `MAX_BODY_LENGTH`) and `paths` the paths.
const SKILL_CREATE_MAX_FIELD_BYTES = 2 * 1024 * 1024;

type Uploading = Request & { oversizedFileName?: string };

/**
 * `storage`, noting the first file that runs past the size limit so the refusal can name it. Noted from that file's
 * own stream: the refusal can come after the next file has begun.
 */
function notingOversized(storage: multer.StorageEngine): multer.StorageEngine {
  return {
    _handleFile(req, file, cb) {
      file.stream.once('limit', () => {
        (req as Uploading).oversizedFileName ??= file.originalname;
      });
      storage._handleFile(req, file, cb);
    },
    _removeFile: (req, file, cb) => storage._removeFile(req, file, cb),
  };
}

/**
 * A file past `maxBytes` is refused as "<name>: too large (limit N MB)", as the skills service words it; any other
 * refusal passes on unchanged to the error middleware.
 */
function namingOversizedFile(
  upload: RequestHandler,
  maxBytes: number,
): RequestHandler {
  return (req, res, next) =>
    upload(req, res, (error?: unknown) => {
      const name = (req as Uploading).oversizedFileName;
      if (
        error instanceof multer.MulterError &&
        error.code === 'LIMIT_FILE_SIZE' &&
        name
      ) {
        next(
          new LargePayloadError(
            `${name}: too large (limit ${Math.round(maxBytes / (1024 * 1024))} MB)`,
          ),
        );
        return;
      }
      next(error);
    });
}

/** UI-B4: the name people see, checked here as Python's `RenameRequest` checks it. */
export const skillRenameSchema = z.object({
  params: z.object({ name: z.string().min(1).max(200) }),
  body: z
    .object({ displayName: z.string().max(120).nullable().optional() })
    .strict(),
});

/** An admin's transfer of one user's skills to another, checked here as Python's `TransferRequest` checks it. */
export const skillTransferSchema = z.object({
  body: z
    .object({
      fromUserId: z.string().min(1).max(128),
      toUserId: z.string().min(1).max(128),
    })
    .strict(),
});

/** Candidate review: the admin's own decision, or through configuration-change approvals where they are bound. */
function candidateDecisions(
  container: Container,
  appConfig: AppConfig,
): { approve: RequestHandler; reject: RequestHandler } {
  if (!container.isBound(CONTROL_PLANE_APPROVALS_FACTORY)) {
    return {
      approve: approveSkillCandidate(appConfig) as RequestHandler,
      reject: rejectSkillCandidate(appConfig) as RequestHandler,
    };
  }
  const bound = container.get<CandidateWorkflowFactory>(
    CONTROL_PLANE_APPROVALS_FACTORY,
  );
  return {
    approve: decideSkillCandidateThroughWorkflow('approve')(
      appConfig,
      bound,
    ) as RequestHandler,
    reject: decideSkillCandidateThroughWorkflow('reject')(
      appConfig,
      bound,
    ) as RequestHandler,
  };
}

export function createSkillsRouter(container: Container): Router {
  const router = Router();
  guardPathParams(router, 'name', 'version', 'candidateId');
  const authMiddleware = container.get<AuthMiddleware>('AuthMiddleware');
  // eslint-disable-next-line @typescript-eslint/unbound-method -- AuthMiddleware binds authenticate in its constructor, and the route tests match the injected function itself
  const { authenticate } = authMiddleware;
  const appConfig = container.get<AppConfig>('AppConfig');
  const logger = (container.get('Logger') as Logger | undefined)
    ?? Logger.getInstance({ service: 'SkillsRoutes' });
  const importLimiter = createSkillsImportRateLimiter(logger);
  const fileUploadLimiter = createSkillFileUploadRateLimiter(logger);
  const createWithFilesLimiter = createSkillCreateWithFilesRateLimiter(logger);

  // Streamed to a private temporary folder, not held in memory, and streamed on to the skills service from there.
  const skillUpload = createMulter({
    storage: notingOversized(requestDiskStorage()),
    limits: { fileSize: SKILL_UPLOAD_MAX_BYTES, files: 1 },
  });
  const skillFileUpload = createMulter({
    storage: notingOversized(requestDiskStorage()),
    limits: { fileSize: SKILL_FILE_MAX_BYTES, files: 1 },
  });
  const skillCreateUpload = createMulter({
    storage: notingOversized(requestDiskStorage()),
    limits: {
      fileSize: SKILL_FILE_MAX_BYTES,
      files: SKILL_CREATE_MAX_FILES,
      fields: 2,
      fieldSize: SKILL_CREATE_MAX_FIELD_BYTES,
    },
    maxRequestBytes: SKILL_CREATE_MAX_REQUEST_BYTES,
  });

  // ---- Catalog / search --------------------------------------------------

  router.get(
    '/',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.SKILL_READ),
    listSkills(appConfig),
  );
  router.get(
    '/_categories',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.SKILL_READ),
    getSkillCategories(appConfig),
  );
  router.get(
    '/_search',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.SKILL_READ),
    searchSkills(appConfig),
  );

  // ---- Learning-loop candidate review (before '/:name' so 'candidates' never matches as a skill name) --

  router.get('/candidates/pending', authMiddleware.authenticate, requireScopes(OAuthScopeNames.SKILL_READ), getPendingSkillCandidates(appConfig));
  const candidates = candidateDecisions(container, appConfig);
  router.post(
    '/candidates/:candidateId/approve',
    authenticate,
    requireScopes(OAuthScopeNames.SKILL_WRITE),
    candidates.approve,
  );
  router.post(
    '/candidates/:candidateId/reject',
    authenticate,
    requireScopes(OAuthScopeNames.SKILL_WRITE),
    candidates.reject,
  );

  // ---- Package import (same ordering guard — 'import' before '/:name') --

  router.post(
    '/import/npm/preview',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.SKILL_WRITE),
    importLimiter,
    previewNpmSkillImport(appConfig),
  );
  router.post(
    '/import/url/preview',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.SKILL_WRITE),
    importLimiter,
    previewUrlSkillImport(appConfig),
  );
  router.post(
    '/import/upload/preview',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.SKILL_WRITE),
    importLimiter,
    namingOversizedFile(skillUpload.single('file'), SKILL_UPLOAD_MAX_BYTES),
    previewUploadSkillImport(appConfig),
  );
  router.post(
    '/import/finalize',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.SKILL_WRITE),
    importLimiter,
    finalizeSkillImport(appConfig),
  );
  router.post(
    '/import/npm/save',
    authenticate,
    requireScopes(OAuthScopeNames.SKILL_WRITE),
    importLimiter,
    saveNpmSkillImport(appConfig),
  );
  router.post(
    '/import/url/save',
    authenticate,
    requireScopes(OAuthScopeNames.SKILL_WRITE),
    importLimiter,
    saveUrlSkillImport(appConfig),
  );
  router.post(
    '/import/upload/save',
    authenticate,
    requireScopes(OAuthScopeNames.SKILL_WRITE),
    importLimiter,
    namingOversizedFile(skillUpload.single('file'), SKILL_UPLOAD_MAX_BYTES),
    saveUploadSkillImport(appConfig),
  );

  // ---- CRUD -----------------------------------------------------------------

  router.get(
    '/commands/provenance',
    authenticate,
    requireScopes(OAuthScopeNames.SKILL_READ),
    getCommandProvenance(appConfig),
  );
  router.post(
    '/',
    authenticate,
    requireScopes(OAuthScopeNames.SKILL_WRITE),
    createSkill(appConfig),
  );
  router.post(
    '/_transfer',
    authenticate,
    requireScopes(OAuthScopeNames.SKILL_WRITE),
    ValidationMiddleware.validate(skillTransferSchema),
    transferSkills(appConfig),
  );
  router.post(
    '/with-files',
    authenticate,
    requireScopes(OAuthScopeNames.SKILL_WRITE),
    createWithFilesLimiter,
    namingOversizedFile(
      skillCreateUpload.array('files', SKILL_CREATE_MAX_FILES),
      SKILL_FILE_MAX_BYTES,
    ),
    createSkillWithFiles(appConfig),
  );
  router.get(
    '/:name',
    authenticate,
    requireScopes(OAuthScopeNames.SKILL_READ),
    getSkill(appConfig),
  );
  router.put(
    '/:name',
    authenticate,
    requireScopes(OAuthScopeNames.SKILL_WRITE),
    updateSkill(appConfig),
  );
  router.patch(
    '/:name/body',
    authenticate,
    requireScopes(OAuthScopeNames.SKILL_WRITE),
    patchSkillBody(appConfig),
  );
  router.post(
    '/:name/rename',
    authenticate,
    requireScopes(OAuthScopeNames.SKILL_WRITE),
    ValidationMiddleware.validate(skillRenameSchema),
    renameSkill(appConfig),
  );
  router.post('/:name/deprecate', authMiddleware.authenticate, requireScopes(OAuthScopeNames.SKILL_WRITE), deprecateSkill(appConfig));
  router.post('/:name/disable', authMiddleware.authenticate, requireScopes(OAuthScopeNames.SKILL_WRITE), disableSkill(appConfig));
  router.post('/:name/enable', authMiddleware.authenticate, requireScopes(OAuthScopeNames.SKILL_WRITE), enableSkill(appConfig));
  router.get('/:name/usage', authMiddleware.authenticate, requireScopes(OAuthScopeNames.SKILL_READ), getSkillUsage(appConfig));
  router.delete('/:name', authMiddleware.authenticate, requireScopes(OAuthScopeNames.SKILL_WRITE), deleteSkill(appConfig));
  router.get('/:name/export', authMiddleware.authenticate, requireScopes(OAuthScopeNames.SKILL_READ), exportSkill(appConfig));

  // ---- Version history ------------------------------------------------------

  router.get(
    '/:name/versions',
    authenticate,
    requireScopes(OAuthScopeNames.SKILL_READ),
    listSkillVersions(appConfig),
  );
  router.get(
    '/:name/versions/:version',
    authenticate,
    requireScopes(OAuthScopeNames.SKILL_READ),
    getSkillVersion(appConfig),
  );
  router.post(
    '/:name/rollback',
    authenticate,
    requireScopes(OAuthScopeNames.SKILL_WRITE),
    rollbackSkill(appConfig),
  );
  router.post(
    '/:name/publish',
    authenticate,
    requireScopes(OAuthScopeNames.SKILL_WRITE),
    publishCommand(appConfig),
  );

  // ---- Bundled resources ------------------------------------------------------

  router.get('/:name/resource', authMiddleware.authenticate, requireScopes(OAuthScopeNames.SKILL_READ), getSkillResource(appConfig));
  router.put('/:name/resource', authMiddleware.authenticate, requireScopes(OAuthScopeNames.SKILL_WRITE), writeSkillResource(appConfig));
  router.put(
    '/:name/resource/file',
    authenticate,
    requireScopes(OAuthScopeNames.SKILL_WRITE),
    fileUploadLimiter,
    namingOversizedFile(skillFileUpload.single('file'), SKILL_FILE_MAX_BYTES),
    uploadSkillResourceFile(appConfig),
  );
  router.delete('/:name/resource', authMiddleware.authenticate, requireScopes(OAuthScopeNames.SKILL_WRITE), removeSkillResource(appConfig));

  return router;
}
