import { randomUUID } from 'crypto';
import { setUntrustedContentHeaders } from '../../../libs/utils/untrusted-content.utils';
import * as crypto from 'crypto';
import { AuthenticatedUserRequest } from './../../../libs/middlewares/types';
import { injectRequestHeaders } from '../../../libs/context/request-context';
import { NextFunction, Request, Response } from 'express';
import { Logger } from '../../../libs/services/logger.service';
import {
  abortOnClientClose,
  releaseOnClientClose,
} from '../../../libs/utils/release-on-close';
import {
  BadRequestError,
  ConflictError,
  ForbiddenError,
  HttpError,
  InternalServerError,
  NotFoundError,
  UnauthorizedError,
} from '../../../libs/errors/http.errors';
import {
  uploadNextVersionToStorage,
  createPlaceholderDocument,
  processUploadsInBackground,
  uploadErrorMessage,
  logUploadBatchEnd,
  FileUploadMetadata,
  PlaceholderResultWithMetadata,
  UploadBatchFailure,
  UploadStreamPublish,
  UPLOAD_STORAGE_CONCURRENCY,
} from '../utils/utils';
import { mapWithConcurrency } from '../../../libs/utils/concurrency.util';
import { isUserOrgAdmin } from '../../user_management/services/user-admin.service';
import { setSampleAccountsSignIn } from '../../user_management/services/demo-accounts.service';
import type { PrincipalDeactivationPort } from '../../agent-harness/application/principal-deactivation';
import axios, { type AxiosResponse } from 'axios';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { AppConfig } from '../../tokens_manager/config/config';
import { getMimeType } from '../../storage/mimetypes/mimetypes';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import {
  executeConnectorCommand,
  handleBackendError,
  handleConnectorResponse,
} from '../../tokens_manager/utils/connector.utils';
import { safeParsePagination } from '../../../utils/safe-integer';
import {
  BackendCallOptions,
  KB_BEING_DELETED_MESSAGE,
  unansweredKind,
} from '../../../libs/errors/backend-error';
import { withCause } from '../../../libs/errors/base.error';
import { classifyError } from '../../../libs/utils/error-class';
import { networkCode } from '../../../libs/http/upstream-call';
import type { ConnectorServiceResponse } from '../../../libs/commands/connector_service/connector.service.command';

/** Shape of the KB detail response used during pre-upload permission checks. */
interface KbCheckData {
  userRole?: string;
  /** `DELETING` while the knowledge base is being deleted. */
  status?: string;
}

/** A pushed record's revision id, as the Python service writes it (`pb1:...`). */
export const PUSHED_REVISION = /^pb[0-9]+:/;

const kbBeingDeleted = (): HttpError =>
  new HttpError('KB_BEING_DELETED', KB_BEING_DELETED_MESSAGE, 409);

/** Fields of the record detail response read before a file replace. */
interface RecordDetailData {
  record?: {
    externalRecordId?: string;
    externalRevisionId?: string;
    mimeType?: string;
    recordName?: string;
    parentNodeId?: string | null;
  };
  knowledgeBase?: { id?: string } | null;
}
import {
  validateNoFormatSpecifiers,
  validateNoXSSInName,
} from '../../../utils/xss-sanitization';
import { FileBufferInfo, RejectedFileInfo } from '../../../libs/middlewares/file_processor/fp.interface';
import {
  CONTENT_MISMATCH_MESSAGE,
  contentMatchesType,
  hasContentSignature,
} from '../../../libs/middlewares/file_processor/fp.service';
import { getFileExtension } from '../../../libs/utils/file-extension.util';
import {
  scopedStorageServiceJwtGenerator,
  signUserActionToken,
} from '../../../libs/utils/createJwt';
import { TokenScopes } from '../../../libs/enums/token-scopes.enum';
import { AuthTokenService } from '../../../libs/services/authtoken.service';
import { StorageVendor } from '../../storage/types/storage.service.types';
import { kbDirectDownloadEnabled } from '../utils/direct-download-switch';
import { createUploadCleanup } from '../utils/upload-cleanup';
import { connectionLimitOf } from '../../../libs/utils/connection-limit';
import {
  assertLimitedReplace,
  assertLimitedUpload,
  isOutsideConnectionLimit,
} from '../utils/limited-upload';
import { storedServiceEndpoint } from '../../storage/utils/service-endpoint';
import { downloadNameToSend } from '../../storage/utils/utils';
import {
  COLLECTION_ACCESS_CHANGED,
  COLLECTION_ACCESS_REMOVED,
  COLLECTION_DELETED,
  COLLECTION_SHARED,
  notifyAccess,
} from '../../notification/registry/access-events';
import { minuteBucket } from '../../notification/registry/audiences';
import { resolveTeamUserIds } from '../../projects/utils/team-membership';
import { getCurrentOrgId } from '../../../libs/context/orgContext';

/** Who the connector service says this call changed; a reply from an older service names no one, so everyone asked is told. */
const changedOr = (changed: unknown, asked: string[]): string[] =>
  Array.isArray(changed)
    ? changed.filter((id): id is string => typeof id === 'string')
    : asked;
const logger = Logger.getInstance({
  service: 'Knowledge Base Controller',
});

/** What a notification says about a collection: its name, left out if it cannot be read, and where it opens. */
const collectionShown = async (
  req: AuthenticatedUserRequest,
  appConfig: AppConfig,
  kbId: string,
): Promise<{ subjectId: string; name?: string; link: string }> => {
  const link = `/knowledge-base/?nodeType=app&nodeId=${encodeURIComponent(kbId)}`;
  try {
    const { data } = await executeConnectorCommand<{ name?: unknown }>(
      `${appConfig.connectorBackend}/api/v1/kb/${encodeURIComponent(kbId)}`,
      HttpMethod.GET,
      req.headers as Record<string, string>,
    );
    const name = data?.name;
    return {
      subjectId: kbId,
      ...(typeof name === 'string' ? { name } : {}),
      link,
    };
  } catch {
    return { subjectId: kbId, link };
  }
};

const KNOWLEDGE_HUB_MIN_QUERY_LENGTH = 2;
const KNOWLEDGE_HUB_MAX_QUERY_LENGTH = 500;
/** Under the ~90 s a browser or proxy waits, so a slow listing fails with a 504 the page can show. */
export const KNOWLEDGE_HUB_NODES_TIMEOUT_MS = 60_000;

/**
 * The search text for a knowledge-hub listing, after trim.
 * Missing stays a browse. Empty, whitespace, or one character is the same
 * minimum-length error the connector service returns. The cap matches that
 * service; HTML is rejected earlier by the XSS middleware.
 */
function knowledgeHubQueryText(raw: unknown): string | undefined {
  if (raw === undefined || raw === null) {
    return undefined;
  }
  // Express turns `?q=a&q=b` into an array. The connector sees one string,
  // the same join URLSearchParams used to forward. An object would stringify
  // to "[object Object]" and pass the length check.
  if (Array.isArray(raw)) {
    const parts: string[] = [];
    for (const part of raw) {
      if (typeof part !== 'string') {
        throw new BadRequestError('Search query must be text');
      }
      parts.push(part);
    }
    return parts.join(',');
  }
  if (typeof raw !== 'string') {
    throw new BadRequestError('Search query must be text');
  }
  return raw;
}

export function knowledgeHubSearchQuery(raw: unknown): string | undefined {
  const text = knowledgeHubQueryText(raw);
  if (text === undefined) {
    return undefined;
  }
  const q = text.trim();
  if (q.length < KNOWLEDGE_HUB_MIN_QUERY_LENGTH) {
    throw new BadRequestError(
      `Search query must be at least ${KNOWLEDGE_HUB_MIN_QUERY_LENGTH} characters`,
    );
  }
  if (q.length > KNOWLEDGE_HUB_MAX_QUERY_LENGTH) {
    throw new BadRequestError(
      `Search query too long (max: ${KNOWLEDGE_HUB_MAX_QUERY_LENGTH} characters)`,
    );
  }
  return q;
}

/**
 * A Knowledge Hub GET: to the read service when one is configured, else to the connector service.
 * A refused connection to the read service (not started yet, restarting) is sent once to the connector
 * service, which serves the same routes. A 5xx or a timeout is not: that would double the load when
 * it is highest. `signal` ends the read when its client leaves: an exact total nobody waits for any
 * more would keep the next one waiting for its turn.
 */
export async function readKnowledgeHub(
  appConfig: Pick<AppConfig, 'connectorBackend' | 'khReadBackend'>,
  path: string,
  headers: Record<string, string>,
  signal?: AbortSignal,
): Promise<ConnectorServiceResponse<unknown>> {
  const options = { timeoutMs: KNOWLEDGE_HUB_NODES_TIMEOUT_MS, signal };
  if (appConfig.khReadBackend !== undefined) {
    try {
      // One attempt: a refused one goes to the connector service below rather than waiting out backoffs.
      return await executeConnectorCommand(
        `${appConfig.khReadBackend}${path}`,
        HttpMethod.GET,
        headers,
        undefined,
        { ...options, retries: 1 },
      );
    } catch (error) {
      if (networkCode(error) !== 'ECONNREFUSED') {
        throw error;
      }
      logger.debug('knowledge_hub.read_service_refused');
    }
  }
  return executeConnectorCommand(
    `${appConfig.connectorBackend}${path}`,
    HttpMethod.GET,
    headers,
    undefined,
    options,
  );
}

/**
 * Get Knowledge Hub nodes (unified browse API)
 * Supports browsing KBs, apps, folders, record groups, and records
 */
export const getKnowledgeHubNodes =
  (appConfig: AppConfig, callOptions: BackendCallOptions = {}) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    let clientGone: AbortSignal | undefined;
    try {
      const { userId, orgId } = req.user || {};
      if (!userId || !orgId) {
        throw new UnauthorizedError('User not authenticated');
      }

      // Build query string from request query params
      const queryParams = new URLSearchParams();
      const searchQuery = knowledgeHubSearchQuery(req.query.q);

      // Map query params (camelCase to snake_case for Python backend)
      const paramMapping: { [key: string]: string } = {
        parentId: 'parent_id',
        view: 'view',
        page: 'page',
        limit: 'limit',
        sortBy: 'sort_by',
        sortOrder: 'sort_order',
        q: 'q',
        nodeTypes: 'node_types',
        recordTypes: 'record_types',
        origins: 'origins',
        connectorIds: 'connector_ids',
        authorIds: 'author_ids',
        modifierIds: 'modifier_ids',
        indexingStatus: 'indexing_status',
        createdAt: 'created_at',
        updatedAt: 'updated_at',
        size: 'size',
        include: 'include',
        cursor: 'cursor',
      };

      for (const [key, snakeKey] of Object.entries(paramMapping)) {
        if (key === 'q') {
          continue;
        }
        const value = req.query[key];
        if (value) {
          queryParams.append(snakeKey, value as string);
        }
      }
      if (searchQuery !== undefined) {
        queryParams.append('q', searchQuery);
      }

      if (req.query.onlyContainers !== undefined) {
        queryParams.append('only_containers', String(req.query.onlyContainers));
      }

      // Tri-state flag (true/false/omitted) — must be forwarded even when
      // explicitly `false`, so `!== undefined` rather than a truthy check.
      if (req.query.flattened !== undefined) {
        queryParams.append('flattened', String(req.query.flattened));
      }

      const { parentType, parentId } = req.params;
      let path = '/api/v1/knowledge-hub/nodes';

      if (parentType && parentId) {
        path += `/${encodeURIComponent(parentType)}/${encodeURIComponent(parentId)}`;
      }

      path += `?${queryParams.toString()}`;

      clientGone = abortOnClientClose(res);
      const response = await readKnowledgeHub(
        appConfig,
        path,
        req.headers as Record<string, string>, // Forwards auth headers
        clientGone,
      );
      // handleConnectorResponse maps without the call options, so a refused
      // credential Node minted is mapped here first.
      if (
        callOptions.credential !== undefined &&
        (response.statusCode < 200 || response.statusCode >= 300)
      ) {
        throw handleBackendError(
          response,
          'get knowledge hub nodes',
          callOptions,
        );
      }

      handleConnectorResponse(
        response,
        res,
        'Getting knowledge hub nodes',
        'Failed to get nodes',
      );
    } catch (error: any) {
      // The client left (another filter, a closed tab): there is nobody to answer.
      if (clientGone?.aborted) return;
      const handleError = handleBackendError(error, 'get knowledge hub nodes');
      next(handleError);
    }
  };

/**
 * The demo data switch is owned by the connector service, which also applies
 * it to search and browsing; these only forward the caller's request.
 */
export const getDemoDataStatus =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      if (!req.user?.userId || !req.user?.orgId) {
        throw new UnauthorizedError('User not authenticated');
      }
      const response = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/demo-data/status`,
        HttpMethod.GET,
        req.headers as Record<string, string>,
      );
      handleConnectorResponse(
        response,
        res,
        'Getting demo data status',
        'Failed to get demo data status',
      );
    } catch (error: unknown) {
      next(handleBackendError(error, 'get demo data status'));
    }
  };

export const setDemoDataPreference =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      if (!req.user?.userId || !req.user?.orgId) {
        throw new UnauthorizedError('User not authenticated');
      }
      const response = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/demo-data/preference`,
        HttpMethod.PUT,
        req.headers as Record<string, string>,
        { include: req.body.include },
      );
      handleConnectorResponse(
        response,
        res,
        'Saving demo data preference',
        'Failed to save demo data preference',
      );
    } catch (error: unknown) {
      next(handleBackendError(error, 'save demo data preference'));
    }
  };

export const setDemoDataWorkspace =
  (
    appConfig: AppConfig,
    deactivation: () => PrincipalDeactivationPort | null = () => null,
  ) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const { userId, orgId } = req.user || {};
      if (!userId || !orgId) {
        throw new UnauthorizedError('User not authenticated');
      }
      if (!(await isUserOrgAdmin(userId, orgId))) {
        throw new ForbiddenError('Only admins can change this for everyone');
      }
      const enabled: boolean = req.body.enabled;
      const url = `${appConfig.connectorBackend}/api/v1/demo-data`;
      const headers = req.headers as Record<string, string>;
      const isOk = (r: { statusCode?: number }): boolean =>
        (r.statusCode ?? 0) >= 200 && (r.statusCode ?? 0) < 300;

      const before = await executeConnectorCommand(
        `${url}/status`,
        HttpMethod.GET,
        headers,
      );
      if (!isOk(before)) {
        throw handleBackendError(before, 'read demo data for everyone');
      }
      const wasEnabled =
        (before.data as { offForEveryone?: boolean } | undefined)
          ?.offForEveryone !== true;

      // Ordered so a failure never leaves the setting "off" while the
      // shared-password sample accounts can still sign in.
      let response: Awaited<ReturnType<typeof executeConnectorCommand>>;
      if (!enabled) {
        // Off: stop the accounts first; if that fails, nothing is saved.
        await setSampleAccountsSignIn(orgId, userId, false, {
          deactivation: deactivation(),
        });
        try {
          response = await executeConnectorCommand(
            `${url}/workspace`,
            HttpMethod.PUT,
            headers,
            { enabled },
          );
        } catch (saveError: unknown) {
          // The reply can be lost after the save, so let the accounts back in
          // only when the setting still reads "on"; if unsure, keep them stopped.
          if (wasEnabled) {
            const after = await executeConnectorCommand(
              `${url}/status`,
              HttpMethod.GET,
              headers,
            ).catch(() => undefined);
            const stillOn =
              !!after &&
              isOk(after) &&
              (after.data as { offForEveryone?: boolean } | undefined)
                ?.offForEveryone === false;
            if (stillOn)
              await setSampleAccountsSignIn(orgId, userId, true, {}, appConfig);
          }
          throw saveError;
        }
        if (!isOk(response) && wasEnabled) {
          // The demo stays on, so its accounts go back to how they were.
          await setSampleAccountsSignIn(orgId, userId, true, {}, appConfig);
        }
      } else {
        // On: save first; a failure after it leaves the accounts stopped, the safe side.
        response = await executeConnectorCommand(
          `${url}/workspace`,
          HttpMethod.PUT,
          headers,
          { enabled },
        );
        if (isOk(response)) {
          await setSampleAccountsSignIn(orgId, userId, true, {}, appConfig);
        }
      }
      handleConnectorResponse(
        response,
        res,
        'Saving demo data for everyone',
        'Failed to save demo data for everyone',
      );
    } catch (error: unknown) {
      next(handleBackendError(error, 'save demo data for everyone'));
    }
  };
export const createKnowledgeBase =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const { userId, orgId } = req.user || {};
      const { kbName } = req.body;

      if (!userId || !orgId) {
        throw new UnauthorizedError('User authentication required');
      }

      // Validate kbName for XSS and format specifiers
      if (kbName) {
        validateNoXSSInName(kbName, 'Knowledge base name');
        validateNoFormatSpecifiers(kbName, 'Knowledge base name');
      }

      const response = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/kb/`,
        HttpMethod.POST,
        req.headers as Record<string, string>,
        {
          name: kbName,
        },
      );

      handleConnectorResponse(
        response,
        res,
        'Creating knowledge base',
        'Knowledge base creation failed',
      );
    } catch (error: any) {
      const handleError = handleBackendError(error, 'create knowledge base');
      next(handleError);
    }
  };

export const getKnowledgeBase =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const { userId } = req.user || {};
      const { kbId } = req.params as { kbId: string };

      if (!userId) {
        throw new UnauthorizedError('User authentication required');
      }

      const response = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/kb/${encodeURIComponent(kbId)}`,
        HttpMethod.GET,
        req.headers as Record<string, string>,
      );

      if (response?.data && typeof response.data === 'object') {
        const data = response.data as Record<string, unknown>;
        const folders = data.folders;
        if (Array.isArray(folders)) {
          for (const folder of folders) {
            if (folder && typeof folder === 'object') {
              delete (folder as Record<string, unknown>).webUrl;
            }
          }
        }
      }

      handleConnectorResponse(
        response,
        res,
        'Getting knowledge base',
        'Knowledge base not found',
      );
    } catch (error: any) {
      const handleError = handleBackendError(error, 'get knowledge base');
      next(handleError);
    }
  };

export const listKnowledgeBases =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const { userId, orgId } = req.user || {};

      if (!userId || !orgId) {
        throw new UnauthorizedError('User authentication required');
      }

      // Extract and parse query parameters with safe integer validation
      let page: number;
      let limit: number;
      try {
        const pagination = safeParsePagination(
          req.query.page as string | undefined,
          req.query.limit as string | undefined,
          1,
          20,
          100,
        );
        page = pagination.page;
        limit = pagination.limit;
      } catch (error: any) {
        throw new BadRequestError(
          error.message || 'Invalid pagination parameters',
        );
      }

      const search = req.query.search ? String(req.query.search) : undefined;

      // Additional validation for search parameter (defense in depth)
      if (search) {
        try {
          validateNoXSSInName(search, 'search parameter');
          validateNoFormatSpecifiers(search, 'search parameter');

          if (search.length > 1000) {
            throw new BadRequestError(
              'Search parameter too long (max 1000 characters)',
            );
          }
        } catch (error: any) {
          throw new BadRequestError(
            error.message ||
              'Search parameter contains potentially dangerous content',
          );
        }
      }

      const permissions = req.query.permissions
        ? String(req.query.permissions).split(',')
        : undefined;
      const sortBy = req.query.sortBy ? String(req.query.sortBy) : 'name';
      const sortOrder = req.query.sortOrder
        ? String(req.query.sortOrder)
        : 'asc';

      // Validate sort parameters
      const validSortFields = [
        'name',
        'createdAtTimestamp',
        'updatedAtTimestamp',
        'userRole',
      ];
      if (!validSortFields.includes(sortBy)) {
        throw new BadRequestError(
          `Invalid sort field. Must be one of: ${validSortFields.join(', ')}`,
        );
      }

      const validSortOrders = ['asc', 'desc'];
      if (!validSortOrders.includes(sortOrder.toLowerCase())) {
        throw new BadRequestError(
          `Invalid sort order. Must be one of: ${validSortOrders.join(', ')}`,
        );
      }

      // Validate permissions filter
      if (permissions) {
        const validPermissions = [
          'OWNER',
          'WRITER',
          'READER',
        ];
        const invalidPermissions = permissions.filter(
          (p) => !validPermissions.includes(p),
        );
        if (invalidPermissions.length > 0) {
          throw new BadRequestError(
            `Invalid permissions: ${invalidPermissions.join(', ')}`,
          );
        }
      }

      const queryParams = new URLSearchParams();
      if (page) queryParams.set('page', String(page));
      if (limit) queryParams.set('limit', String(limit));
      if (search) queryParams.set('search', String(search));
      if (permissions)
        queryParams.set('permissions', String(permissions?.join(',')));
      if (sortBy) queryParams.set('sort_by', String(sortBy));
      if (sortOrder) queryParams.set('sort_order', String(sortOrder));

      const response = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/kb/?${queryParams.toString()}`,
        HttpMethod.GET,
        req.headers as Record<string, string>,
      );

      if (response?.data && typeof response.data === 'object') {
        const data = response.data as Record<string, unknown>;
        const knowledgeBases = data.knowledgeBases;
        if (Array.isArray(knowledgeBases)) {
          for (const kb of knowledgeBases) {
            if (!kb || typeof kb !== 'object') continue;
            const folders = (kb as Record<string, unknown>).folders;
            if (!Array.isArray(folders)) continue;
            for (const folder of folders) {
              if (folder && typeof folder === 'object') {
                delete (folder as Record<string, unknown>).webUrl;
              }
            }
          }
        }
      }

      handleConnectorResponse(
        response,
        res,
        'Getting knowledge bases',
        'Knowledge bases not found',
      );

      // Log successful retrieval
      logger.debug('Knowledge bases retrieved successfully');
    } catch (error: any) {
      const handleError = handleBackendError(error, 'list knowledge bases');
      next(handleError);
    }
  };

export const updateKnowledgeBase =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const { userId } = req.user || {};
      const { kbId } = req.params as { kbId: string };
      const { kbName } = req.body;

      if (!userId) {
        throw new UnauthorizedError('User authentication required');
      }

      // Validate kbName for XSS and format specifiers
      if (kbName) {
        validateNoXSSInName(kbName, 'Knowledge base name');
        validateNoFormatSpecifiers(kbName, 'Knowledge base name');
      }

      const response = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/kb/${encodeURIComponent(kbId)}`,
        HttpMethod.PUT,
        req.headers as Record<string, string>,
        {
          name: kbName,
        },
      );

      handleConnectorResponse(
        response,
        res,
        'Updating knowledge base',
        'Knowledge base not found',
      );
    } catch (error: any) {
      const handleError = handleBackendError(error, 'update knowledge base');
      next(handleError);
    }
  };

export const deleteKnowledgeBase =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const { userId } = req.user || {};
      const { kbId } = req.params as { kbId: string };

      if (!userId) {
        throw new UnauthorizedError('User authentication required');
      }

      const response = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/kb/${encodeURIComponent(kbId)}`,
        HttpMethod.DELETE,
        req.headers as Record<string, string>,
      );

      const { notifyUsers, notifyTeams, name, ...shown } = (response.data ??
        {}) as Record<string, unknown>;
      handleConnectorResponse(
        response.data ? { ...response, data: shown } : response,
        res,
        'Deleting knowledge base',
        'Knowledge base not found',
      );
      const told = {
        subjectId: kbId,
        name: typeof name === 'string' ? name : undefined,
        bucket: minuteBucket(),
      };
      notifyAccess(
        COLLECTION_DELETED,
        getCurrentOrgId(),
        notifyUsers,
        userId,
        told,
      );
      void resolveTeamUserIds(req, appConfig, notifyTeams).then((members) => {
        notifyAccess(
          COLLECTION_DELETED,
          getCurrentOrgId(),
          members,
          userId,
          told,
        );
      });
    } catch (error: any) {
      const handleError = handleBackendError(error, 'delete knowledge base');
      next(handleError);
    }
  };

export const createFolder =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const { userId, orgId } = req.user || {};
      const { kbId } = req.params as { kbId: string };
      // For the subfolder route (/:kbId/folder/:folderId/subfolder) the parent
      // id is a path parameter; the root-folder route passes it as a query
      // param. If both are passed, verify they do not conflict to avoid creating
      // the folder under the wrong parent.
      const pathFolderId = (req.params as { folderId?: string }).folderId;
      const queryFolderId = (req.query as { folderId?: string }).folderId;
      if (pathFolderId && queryFolderId && pathFolderId !== queryFolderId) {
        throw new BadRequestError(
          'Conflicting folderId in path and query parameters',
        );
      }
      const folderId: string | undefined = pathFolderId ?? queryFolderId;
      const { folderName } = req.body;

      if (!userId || !orgId) {
        throw new UnauthorizedError('User authentication required');
      }

      if (folderName) {
        validateNoXSSInName(folderName, 'Folder name');
        validateNoFormatSpecifiers(folderName, 'Folder name');
      }

      const connectorUrl = folderId
        ? `${appConfig.connectorBackend}/api/v1/kb/${encodeURIComponent(kbId)}/folder/${encodeURIComponent(folderId)}/subfolder`
        : `${appConfig.connectorBackend}/api/v1/kb/${encodeURIComponent(kbId)}/folder`;

      const response = await executeConnectorCommand(
        connectorUrl,
        HttpMethod.POST,
        req.headers as Record<string, string>,
        {
          name: folderName,
        },
      );

      if (response?.data && typeof response.data === 'object') {
        delete (response.data as Record<string, unknown>).webUrl;
      }

      handleConnectorResponse(
        response,
        res,
        folderId ? 'Creating nested folder' : 'Creating folder',
        'Folder not found',
      );
    } catch (error: any) {
      const handleError = handleBackendError(error, 'create folder');
      next(handleError);
    }
  };

export const updateFolder =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const { userId } = req.user || {};
      const { kbId, folderId } = req.params as {
        kbId: string;
        folderId: string;
      };
      const { folderName } = req.body;
      if (!userId) {
        throw new UnauthorizedError('User authentication required');
      }

      // Validate folderName for XSS and format specifiers
      if (folderName) {
        validateNoXSSInName(folderName, 'Folder name');
        validateNoFormatSpecifiers(folderName, 'Folder name');
      }

      const response = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/kb/${encodeURIComponent(kbId)}/folder/${encodeURIComponent(folderId)}`,
        HttpMethod.PUT,
        req.headers as Record<string, string>,
        { name: folderName },
      );

      handleConnectorResponse(
        response,
        res,
        'Updating folder',
        'Folder not found',
      );
    } catch (error: any) {
      const handleError = handleBackendError(error, 'update folder');
      next(handleError);
    }
  };

export const deleteFolder =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const { userId } = req.user || {};
      const { kbId, folderId } = req.params as {
        kbId: string;
        folderId: string;
      };
      if (!userId) {
        throw new UnauthorizedError('User authentication required');
      }

      const response = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/kb/${encodeURIComponent(kbId)}/folder/${encodeURIComponent(folderId)}`,
        HttpMethod.DELETE,
        req.headers as Record<string, string>,
      );

      handleConnectorResponse(
        response,
        res,
        'Deleting folder',
        'Folder not found',
      );
    } catch (error: any) {
      const handleError = handleBackendError(error, 'delete folder');
      next(handleError);
    }
  };

/** What the uploader is told when a file's placeholder could not be created. */
const placeholderErrorMessage = (err: unknown): string =>
  uploadErrorMessage(err, 'Failed to create placeholder document');

// SSE headers for the streaming upload response. No global compression is
// applied (it would buffer SSE), `X-Accel-Buffering: no` disables proxy
// buffering, and the per-response socket timeout is cleared so a long upload
// stream is not closed by Node's default 120s timeout.
const UPLOAD_SSE_HEADERS = {
  'Content-Type': 'text/event-stream; charset=utf-8',
  'Cache-Control': 'no-cache, no-transform',
  Connection: 'keep-alive',
  'X-Accel-Buffering': 'no',
} as const;

// Heartbeat cadence and a bounded per-socket timeout so a stuck/half-open
// connection is eventually reclaimed. We emit a keepalive every 1s — matching
// the Python chat-streaming backend's `send_keepalive` (interval=1s) — because
// Cloudflare aggressively reaps connections that go quiet, and a 1s comment
// stream is the cheapest reliable way to keep the upload stream warm end to end.
const UPLOAD_HEARTBEAT_MS = 1_000;
const UPLOAD_SOCKET_TIMEOUT_MS = 5 * 60 * 1000;

const writeUploadEvent = (
  res: Response,
  event: string,
  data: Record<string, unknown>,
): void => {
  // The client can drop mid-stream; writing to a closed socket throws
  // EPIPE / ERR_STREAM_WRITE_AFTER_END. Skip if the response already ended and
  // swallow any write error here (debug, not error) so a disconnect is never
  // surfaced by the caller as a catastrophic upload failure.
  if (res.writableEnded || res.destroyed) return;
  try {
    res.write(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`);
    (res as unknown as { flush?: () => void }).flush?.();
  } catch (err) {
    logger.debug('Skipped upload event write; socket likely closed', {
      event,
      error: err instanceof Error ? err.message : String(err),
    });
  }
};

/**
 * Streams one batch upload as Server-Sent Events: the upload POST response IS
 * the event stream. It emits a terminal `file:succeeded` / `file:failed` per
 * file (synchronous rejections first, then storage-upload + indexing outcomes)
 * and a final `done` summary, then ends the response. Validation/permission
 * errors are handled by the caller BEFORE this runs (so they can still be a
 * normal 4xx); once streaming begins, all failures are streamed.
 */
const streamKbUpload = async (opts: {
  req: AuthenticatedUserRequest;
  res: Response;
  fileBuffers: FileBufferInfo[];
  rejectedFiles: RejectedFileInfo[];
  orgId: string;
  kbId: string;
  isVersioned: boolean;
  keyValueStoreService: KeyValueStoreService;
  appConfig: AppConfig;
  pythonServiceUrl: string;
  /** The destination folder, when the upload targets one; bound into the upload grant. */
  folderId?: string;
}): Promise<void> => {
  const {
    req,
    res,
    fileBuffers,
    rejectedFiles,
    orgId,
    kbId,
    isVersioned,
    keyValueStoreService,
    appConfig,
    pythonServiceUrl,
    folderId,
  } = opts;

  const userId = req.user?.userId;

  res.writeHead(200, UPLOAD_SSE_HEADERS);
  // Bounded (not infinite) so a half-open/stuck socket is eventually reclaimed.
  // Heartbeats below keep a legitimately-slow upload from hitting it.
  req.socket?.setTimeout?.(UPLOAD_SOCKET_TIMEOUT_MS);
  res.write(': connected\n\n');
  (res as unknown as { flush?: () => void }).flush?.();

  // Heartbeat comments keep proxies from killing an idle connection during slow
  // storage/index work and let the client's idle-watchdog distinguish "slow" from
  // "dead". Stopped in `finally`. Writes to a closed socket are swallowed.
  const heartbeat = setInterval(() => {
    try {
      res.write(': keepalive\n\n');
      (res as unknown as { flush?: () => void }).flush?.();
    } catch {
      // Socket closed — stop firing immediately (final cleanup still runs in
      // `finally`). Avoids useless writes while background processing finishes.
      clearInterval(heartbeat);
    }
  }, UPLOAD_HEARTBEAT_MS);
  heartbeat.unref?.();

  const publish: UploadStreamPublish = (event, data) =>
    writeUploadEvent(res, event, data);

  const startedAt = Date.now();
  const total = fileBuffers.length + rejectedFiles.length;
  let succeeded = 0;
  let failed = 0;
  let failure: UploadBatchFailure | undefined;

  try {
    // One scoped storage-service token for this upload request (valid 1h, reused
    // for every file's internal storage call). Carries orgId + userId so the
    // storage service keeps org scoping and initiator attribution, while routing
    // through the INTERNAL storage route instead of the user-facing /upload
    // route. Minted inside the try so a config error streams as an `error` event
    // rather than silently aborting after headers are sent.
    const storageToken = scopedStorageServiceJwtGenerator(
      orgId,
      appConfig.scopedJwtSecret,
      userId,
    );
    const cleanup = createUploadCleanup({
      storageUrl: () =>
        storedServiceEndpoint(
          keyValueStoreService,
          'storage',
          appConfig.storage.endpoint,
        ),
      storageToken,
      connectorBackend: appConfig.connectorBackend,
      kbId,
      headers: req.headers as Record<string, string>,
      logger,
    });

    // 1) Files the processor rejected up front (oversize / unsupported type).
    for (const rf of rejectedFiles) {
      publish('file:failed', {
        fileName: rf.originalname,
        filePath: rf.filePath,
        extension:
          getFileExtension(rf.filePath) ??
          getFileExtension(rf.originalname) ??
          undefined,
        errors: [rf.error],
        reason: rf.reason,
        stage: 'upload',
      });
      failed += 1;
    }

    // 2) Create a placeholder (storage) document per accepted file, with
    //    BOUNDED CONCURRENCY. For local-disk storage the file bytes are sent
    //    here, and for S3/Azure the signed-URL round-trip happens here, so doing
    //    this sequentially let one large file stall every other file. Now up to
    //    UPLOAD_STORAGE_CONCURRENCY run at once; each occupies one slot.
    const currentTime = Date.now();
    const placeholderOutcomes = await mapWithConcurrency(
      fileBuffers,
      UPLOAD_STORAGE_CONCURRENCY,
      async (file): Promise<PlaceholderResultWithMetadata | null> => {
        // If the client has gone away mid-batch, skip the per-file HTTP
        // round-trip to the storage service — no one is listening for it.
        if (req.socket?.destroyed) return null;

        const { originalname, mimetype, size, filePath, lastModified } = file;
        const fileName = filePath.includes('/')
          ? filePath.split('/').pop() || originalname
          : filePath;
        const extension = getFileExtension(fileName);
        const correctMimeType = (extension && getMimeType(extension)) || mimetype;
        const key: string = randomUUID();
        const webUrl = `/record/${key}`;
        const validLastModified =
          lastModified && !isNaN(lastModified) && lastModified > 0
            ? lastModified
            : currentTime;
        const metadata: FileUploadMetadata = {
          file,
          filePath,
          fileName,
          extension,
          correctMimeType,
          key,
          webUrl,
          validLastModified,
          size,
        };
        try {
          // Before anything is stored: storage reads a backslash as a folder, and refuses these.
          if (
            fileName.split('\\').some((part) => part === '..' || part === '.')
          ) {
            throw new BadRequestError(
              'A file name cannot have ".\\" or "..\\" in it. Rename the file, then upload it again.',
            );
          }
          const placeholderResult = await createPlaceholderDocument(
            req,
            file,
            fileName,
            isVersioned,
            keyValueStoreService,
            appConfig.storage,
            storageToken,
            kbId,
          );
          return { placeholderResult, metadata };
        } catch (placeholderError: any) {
          const errorMessage = placeholderErrorMessage(placeholderError);
          publish('file:failed', {
            recordId: key,
            fileName,
            filePath,
            extension: extension ?? undefined,
            errors: [errorMessage],
            stage: 'upload',
          });
          failed += 1;
          logger.debug('Failed to create placeholder document for file', {
            error_class: classifyError(placeholderError),
          });
          return null;
        }
      },
    );
    const placeholderResults: PlaceholderResultWithMetadata[] =
      placeholderOutcomes.filter(
        (r): r is PlaceholderResultWithMetadata => r !== null,
      );

    // 3) Upload to storage + create records via indexing, streaming each
    //    file's terminal outcome as it settles.
    if (placeholderResults.length > 0) {
      const counts = await processUploadsInBackground(
        placeholderResults,
        orgId,
        kbId,
        currentTime,
        pythonServiceUrl,
        req.headers as Record<string, string>,
        logger,
        publish,
        {
          secret: appConfig.scopedJwtSecret,
          userId: String(userId ?? ''),
          folderId,
        },
        cleanup,
      );
      succeeded += counts.succeeded;
      failed += counts.failed;
      failure = counts.failure;
    }

    writeUploadEvent(res, 'done', { summary: { total, succeeded, failed } });
    logUploadBatchEnd(
      logger,
      { files: total, succeeded, failed },
      startedAt,
      failure,
    );
  } catch (error: any) {
    logger.error('Streaming upload failed', { error });
    try {
      writeUploadEvent(res, 'error', {
        message: error?.message || 'Upload failed',
      });
    } catch {
      /* socket already closed */
    }
  } finally {
    clearInterval(heartbeat);
    try {
      res.end();
    } catch {
      /* socket already closed */
    }
  }
};

/**
 * Verify the KB exists and the caller has write permission before touching
 * storage. The GET /kb endpoint returns 200 for ANY role (READER
 * included), so a 200 alone is insufficient — we must inspect `userRole` in the
 * response body. Throws the appropriate HTTP error otherwise.
 */
const UPLOAD_REFUSED_MESSAGE =
  'You do not have permission to upload to this knowledge base';

/** True when the folder was already asked, as for a connected app that holds only the folder. */
const assertKbWritePermission = async (
  connectorBackend: string,
  kbId: string,
  headers: Record<string, string>,
  folderId?: string,
): Promise<boolean> => {
  const kbCheckResponse = await executeConnectorCommand(
    `${connectorBackend}/api/v1/kb/${encodeURIComponent(kbId)}`,
    HttpMethod.GET,
    headers,
  );
  if (kbCheckResponse.statusCode === 404) {
    throw new NotFoundError('Knowledge base not found');
  }
  if (isOutsideConnectionLimit(kbCheckResponse)) {
    await assertLimitedUpload(
      connectorBackend,
      kbId,
      folderId,
      headers,
      UPLOAD_REFUSED_MESSAGE,
    );
    return true;
  }
  if (kbCheckResponse.statusCode === 403) {
    throw new ForbiddenError(UPLOAD_REFUSED_MESSAGE);
  }
  if (kbCheckResponse.statusCode !== 200) {
    throw handleBackendError(kbCheckResponse, 'verify knowledge base access');
  }
  const kbCheck = kbCheckResponse.data as KbCheckData | undefined;
  const kbUserRole = kbCheck?.userRole;
  if (!kbUserRole || !['OWNER', 'WRITER'].includes(kbUserRole)) {
    throw new ForbiddenError(UPLOAD_REFUSED_MESSAGE);
  }
  // After the role check, so a caller with no access cannot learn the state of the KB.
  if (kbCheck.status === 'DELETING') {
    throw kbBeingDeleted();
  }
  return false;
};

/**
 * Upload records to a Knowledge Base root or folder. Optional `folderId` query
 * param targets a folder; omit for KB root. The POST response is an SSE stream
 * of per-file outcomes (see streamKbUpload). Files are processed by the file
 * processor middleware which attaches filePath/lastModified to each buffer.
 */
export const uploadRecords =
  (
    keyValueStoreService: KeyValueStoreService,
    appConfig: AppConfig,
  ) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const fileBuffers: FileBufferInfo[] = req.body.fileBuffers || [];
      // Files dropped by the processor (oversize / unsupported type). Streamed
      // back as per-file failures rather than failing the whole batch.
      const rejectedFiles: RejectedFileInfo[] = req.body.rejectedFiles || [];
      const userId = req.user?.userId;
      const orgId = req.user?.orgId;
      const { kbId } = req.params;
      const folderId = req.query.folderId as string | undefined;
      const isVersioned = req.body.isVersioned ?? true;

      // Validation
      if (!userId || !orgId) {
        throw new UnauthorizedError(
          'User not authenticated or missing organization ID',
        );
      }

      if (!kbId) {
        throw new BadRequestError('Knowledge Base ID is required');
      }
      if (fileBuffers.length === 0 && rejectedFiles.length === 0) {
        throw new BadRequestError('Knowledge Base ID and files are required');
      }

      // Verify KB exists and caller has write permission before touching storage.
      const folderChecked = await assertKbWritePermission(
        appConfig.connectorBackend,
        kbId,
        req.headers as Record<string, string>,
        folderId,
      );

      if (folderId && !folderChecked) {
        // Validate folder exists and belongs to the KB before creating any placeholders.
        // This turns the silent background failure (which returned 200) into a proper 404/403.
        const validationResponse = await executeConnectorCommand(
          `${appConfig.connectorBackend}/api/v1/kb/${encodeURIComponent(kbId)}/folder/${encodeURIComponent(folderId)}/validate`,
          HttpMethod.GET,
          req.headers as Record<string, string>,
        );
        if (
          validationResponse.statusCode < 200 ||
          validationResponse.statusCode >= 300
        ) {
          throw handleBackendError(
            validationResponse,
            'validate folder for upload',
          );
        }
      }

      logger.debug(
        folderId
          ? 'Processing file upload to folder'
          : 'Processing file upload to KB',
        { files: fileBuffers.length },
      );

      const pythonServiceUrl = folderId
        ? `${appConfig.connectorBackend}/api/v1/kb/${encodeURIComponent(kbId)}/folder/${encodeURIComponent(folderId)}/upload`
        : `${appConfig.connectorBackend}/api/v1/kb/${encodeURIComponent(kbId)}/upload`;

      // Stream every file's outcome (rejections, storage upload, indexing) as
      // SSE on this response. Validation/permission errors above are still
      // normal 4xx; from here the response is a stream.
      await streamKbUpload({
        req,
        res,
        fileBuffers,
        rejectedFiles,
        orgId,
        kbId,
        isVersioned,
        keyValueStoreService,
        appConfig,
        pythonServiceUrl,
        folderId,
      });
    } catch (error: any) {
      // streamKbUpload handles its own errors after headers are sent, so this
      // only catches pre-stream validation/permission errors.
      if (res.headersSent) {
        return;
      }
      const backendError = handleBackendError(error, 'Record upload api');
      next(backendError);
    }
  };

const STORED_FILE_MISSING_MESSAGE =
  'The stored file for this record is missing. Delete this record and upload the file again.';

export const updateRecord =
  (keyValueStoreService: KeyValueStoreService, appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const { recordId } = req.params as { recordId: string };
      const { userId, orgId } = req.user || {};
      let { recordName } = req.body || {};
      const nameSent = Boolean(recordName);

      if (!userId || !orgId) {
        throw new BadRequestError('User authentication is required');
      }

      // Check if there's a file in the request
      const hasFileBuffer = req.body.fileBuffer && req.body.fileBuffer.buffer;
      let originalname, mimetype, size, extension, lastModified, sha256Hash;

      if (hasFileBuffer) {
        ({ originalname, mimetype, size, lastModified } = req.body.fileBuffer);

        // Extract extension from filename (canonical last-dot derivation)
        extension = getFileExtension(originalname);
        // Calculate SHA-256 checksum for security
        const buffer = req.body.fileBuffer.buffer;
        sha256Hash = crypto.createHash('sha256').update(buffer).digest('hex');
      }

      if (!recordName) {
        recordName = originalname;
      }

      // Validate recordName for XSS and format specifiers
      // This validation happens after we've determined the final recordName value
      if (recordName) {
        validateNoXSSInName(recordName, 'Record name');
        validateNoFormatSpecifiers(recordName, 'Record name');
      }

      // Prepare update data with timestamp
      const updatedData = {
        recordName,
      };

      // Add file-related data if file is being uploaded
      let fileMetadata = null;
      if (hasFileBuffer) {
        fileMetadata = {
          originalname,
          mimetype,
          size,
          extension,
          lastModified,
          sha256Hash,
          // Same clock and stage as the file processor's fallback for a missing
          // lastModified. Python's own clock is read after the storage upload
          // below, which has no time limit, so it cannot tell the two apart.
          receivedAt: Date.now(),
        };

        // Get filename without extension to use as record name, unless the caller named the record
        if (!nameSent && originalname && originalname.includes('.')) {
          const lastDotIndex = originalname.lastIndexOf('.');
          if (lastDotIndex > 0) {
            const fileNameWithoutExt = originalname.substring(0, lastDotIndex);
            // Validate the filename (without extension) for XSS
            validateNoXSSInName(fileNameWithoutExt, 'Record name');
            validateNoFormatSpecifiers(fileNameWithoutExt, 'Record name');
            updatedData.recordName = fileNameWithoutExt;
          }
        }
      }

      // STEP 1: If there's a file to upload, upload to storage FIRST (before DB update)
      // This ensures the new content is available when the indexing service
      // receives the update event and tries to download it.
      let fileUploaded = false;
      let storageDocumentId = null;
      let restorePreviousFile: (() => Promise<void>) | undefined;

      if (hasFileBuffer) {
        // Get the existing record's externalRecordId for storage upload
        const getRecordResponse = await executeConnectorCommand(
          `${appConfig.connectorBackend}/api/v1/records/${encodeURIComponent(recordId)}`,
          HttpMethod.GET,
          req.headers as Record<string, string>,
        );

        if (getRecordResponse.statusCode < 200 || getRecordResponse.statusCode >= 300) {
          throw handleBackendError(getRecordResponse, 'get record for update');
        }

        // The new file is stored before the Python update checks the KB role, so the
        // same check runs here or a KB reader's file replaces the stored one anyway.
        const recordDetail = (getRecordResponse.data ?? {}) as RecordDetailData;
        const kbId = recordDetail.knowledgeBase?.id;
        if (kbId) {
          await assertKbWritePermission(
            appConfig.connectorBackend,
            kbId,
            req.headers as Record<string, string>,
          );
        } else if (connectionLimitOf(req.user)) {
          await assertLimitedReplace(
            appConfig.connectorBackend,
            recordId,
            updatedData,
            req.headers as Record<string, string>,
            UPLOAD_REFUSED_MESSAGE,
          );
        } else {
          throw new ForbiddenError('You do not have permission to edit this record');
        }

        // A pushed record's content is whatever its pusher sent; a file replaced here would be
        // overwritten by the next push and would break the revision the record names.
        if (
          PUSHED_REVISION.test(recordDetail.record?.externalRevisionId ?? '')
        ) {
          throw new HttpError(
            'RECORD_IS_PUSHED',
            'This record was pushed through the API, so its file cannot be replaced here. Push a new version instead.',
            409,
          );
        }

        // The record keeps its type, and the stream serves the new bytes under it.
        const recordMimeType = recordDetail.record?.mimeType;
        if (
          !contentMatchesType(
            hasFileBuffer as Buffer, // the uploaded bytes (see hasFileBuffer above)
            recordMimeType,
          )
        ) {
          throw new BadRequestError(CONTENT_MISMATCH_MESSAGE);
        }

        storageDocumentId = recordDetail?.record?.externalRecordId;

        if (!storageDocumentId) {
          logger.error('No external record ID found on existing record');
          throw new BadRequestError(
            'Cannot update file: No external record ID found for this record',
          );
        }

        // The connector checks the new name when it saves, after the file is stored: a refusal
        // must come before that, while the old file is still in place.
        const currentName = recordDetail.record?.recordName;
        if (currentName && currentName !== updatedData.recordName) {
          const nameCheck = await executeConnectorCommand(
            `${appConfig.connectorBackend}/api/v1/kb/record/${encodeURIComponent(recordId)}`,
            HttpMethod.PUT,
            req.headers as Record<string, string>,
            { updates: updatedData, checkOnly: true },
          );
          if (nameCheck.statusCode < 200 || nameCheck.statusCode >= 300) {
            throw handleBackendError(nameCheck, 'update record');
          }
        }

        logger.debug('Uploading new version of file to storage', {
          fileSize: size,
          mimeType: mimetype,
          extension,
          storageDocumentId: storageDocumentId,
        });

        try {
          const fileBuffer = req.body.fileBuffer as FileBufferInfo;
          // Store the checked bytes under the type they were checked against, not the client's.
          if (hasContentSignature(recordMimeType)) {
            fileBuffer.mimetype = recordMimeType;
          }
          const storageToken = scopedStorageServiceJwtGenerator(
            orgId,
            appConfig.scopedJwtSecret,
            userId,
          );
          const stored = await uploadNextVersionToStorage(
            req,
            fileBuffer,
            storageDocumentId,
            keyValueStoreService,
            appConfig.storage,
            storageToken,
          );
          restorePreviousFile = stored.restorePrevious;

          logger.debug('File uploaded to storage successfully', {
            storageDocumentId,
          });

          fileUploaded = true;
        } catch (storageError: unknown) {
          const status = (
            storageError as { response?: { status?: unknown } } | null
          )?.response?.status;
          if (status === 404) {
            throw withCause(new ConflictError(STORED_FILE_MISSING_MESSAGE), {
              status,
            });
          }
          throw handleBackendError(storageError, 'save this file', {
            credential: 'service',
          });
        }
      }

      // STEP 2: Update the record in the database (triggers reindex event via Kafka)
      // Blob is already uploaded at this point, so indexing service will find new content.

      // Call the Python service to update the record
      const response = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/kb/record/${encodeURIComponent(recordId)}`,
        HttpMethod.PUT,
        req.headers as Record<string, string>,
        {
          updates: updatedData,
          fileMetadata: fileMetadata,
        },
      );
      if (response.statusCode < 200 || response.statusCode >= 300) {
        // The connector answers a 4xx, or marks a refusal, before it saves anything, so the old bytes go back;
        // after any other 5xx or no answer the update may have been saved, so the new bytes stay with it.
        if (
          restorePreviousFile &&
          (response.statusCode < 500 ||
            response.headers?.['x-nothing-saved'] === 'true')
        ) {
          try {
            await restorePreviousFile();
          } catch (restoreError) {
            logger.error('Restoring the replaced file failed', {
              recordId,
              storageDocumentId,
              error: restoreError,
            });
          }
        }
        throw handleBackendError(response, 'update record');
      }

      const updateRecordResponse = response.data as any;

      if (!updateRecordResponse || !updateRecordResponse.updatedRecord) {
        throw new InternalServerError(
          'Python service indicated failure to update record',
        );
      }

      const updateResult = updateRecordResponse.updatedRecord;

      // Return the updated record
      res.status(200).json({
        message: fileUploaded
          ? 'Record updated with new file version'
          : 'Record updated successfully',
        record: updateResult,
        fileUploaded,
        meta: {
          requestId: req.context?.requestId,
          timestamp: new Date().toISOString(),
        },
      });
    } catch (error: any) {
      const handleError = handleBackendError(error, 'update record');
      next(handleError);
    }
  };

export const getRecordById =
  (appConfig: AppConfig) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    try {
      const { recordId } = req.params as { recordId: string };
      const { userId, orgId } = req.user || {};

      // Validate user authentication
      if (!userId || !orgId) {
        throw new UnauthorizedError(
          'User not authenticated or missing organization ID',
        );
      }

      // Call the Python service to get record
      const response = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/records/${encodeURIComponent(recordId)}`,
        HttpMethod.GET,
        req.headers as Record<string, string>,
      );

      const responseForClient: Record<string, any> = { ...response, data: { ...(response?.data || {}) } };

      if (responseForClient.statusCode === 404) {
        // A record whose connector was deleted answers 404 with its own detail (content-open intent);
        // a missing record keeps the generic message.
        const detail: unknown = (
          responseForClient.data as { detail?: unknown } | undefined
        )?.detail;
        throw new NotFoundError(
          typeof detail === 'string' && /connector/i.test(detail)
            ? detail
            : 'Record not found',
        );
      }

      if (responseForClient.data?.record) {
        responseForClient.data.record = { ...responseForClient.data.record };
        // TODO: Move this response shaping into a typed mapper once the connector contract drops record._id.
        delete responseForClient.data.record._id;
        delete responseForClient.data.record._rev;
        const record = responseForClient.data.record as Record<
          string,
          Record<string, unknown> | undefined
        >;
        for (const kind of ['fileRecord', 'mailRecord', 'ticketRecord']) {
          const details = record[kind];
          if (!details) continue;
          const { _rev, _key, _id, ...shown } = details;
          record[kind] = shown;
        }
      }

      handleConnectorResponse(
        responseForClient,
        res,
        'Getting record by id',
        'Record not found',
      );

    } catch (error: any) {
      const handleError = handleBackendError(error, 'get record by id');
      next(handleError);
      return; // Added return statement
    }
  };

export const reindexRecord =
  (appConfig: AppConfig) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    try {
      const { recordId } = req.params as { recordId: string };
      const { userId, orgId } = req.user || {};
      const { depth = 0, force = false, statusFilters } = req.body || {};

      // Validate user authentication
      if (!userId || !orgId) {
        throw new UnauthorizedError(
          'User not authenticated or missing organization ID',
        );
      }

      const reindexBody: { depth: number; force: boolean; statusFilters?: string[] } = {
        depth,
        force,
      };
      if (statusFilters?.length) {
        reindexBody.statusFilters = statusFilters;
      }

      // Call the Python service to reindex record
      const response = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/records/${encodeURIComponent(recordId)}/reindex`,
        HttpMethod.POST,
        req.headers as Record<string, string>,
        reindexBody,
      );

      handleConnectorResponse(
        response,
        res,
        'Record not found',
        'Record not reindexed',
      );

    } catch (error: any) {
      const handleError = handleBackendError(error, 'reindex record');
      next(handleError);
      return;
    }
  };

export const reindexRecordGroup =
  (appConfig: AppConfig) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    try {
      const { recordGroupId } = req.params as { recordGroupId: string };
      const { userId, orgId } = req.user || {};
      const { depth = 0, force = false, statusFilters } = req.body || {};

      // Validate user authentication
      if (!userId || !orgId) {
        throw new UnauthorizedError(
          'User not authenticated or missing organization ID',
        );
      }

      const reindexBody: { depth: number; force: boolean; statusFilters?: string[] } = {
        depth,
        force,
      };
      if (statusFilters?.length) {
        reindexBody.statusFilters = statusFilters;
      }

      // Call the Python service to reindex record group
      const response = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/record-groups/${encodeURIComponent(recordGroupId)}/reindex`,
        HttpMethod.POST,
        req.headers as Record<string, string>,
        reindexBody,
      );

      handleConnectorResponse(
        response,
        res,
        'Record group not found',
        'Record group not reindexed',
      );

    } catch (error: any) {
      const handleError = handleBackendError(error, 'reindex record group');
      next(handleError);
      return;
    }
  };

export const deleteRecord =
  (appConfig: AppConfig) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    try {
      const { recordId } = req.params as { recordId: string };
      const { userId, orgId } = req.user || {};

      // Validate user authentication
      if (!userId || !orgId) {
        throw new UnauthorizedError(
          'User not authenticated or missing organization ID',
        );
      }

      // Call the Python service to get record
      const response = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/records/${encodeURIComponent(recordId)}`,
        HttpMethod.DELETE,
        req.headers as Record<string, string>,
      );

      handleConnectorResponse(
        response,
        res,
        'Deleting record',
        'Record not deleted',
      );

    } catch (error: any) {
      next(error);
      return; // Added return statement
    }
  };

/**
 * Bring a deleted item back from the trash, with everything deleted along with it.
 * The connector service checks the caller's role on the collection.
 */
export const restoreRecord =
  (appConfig: AppConfig) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    try {
      const { recordId } = req.params as { recordId: string };
      const { userId, orgId } = req.user || {};
      if (!userId || !orgId) {
        throw new UnauthorizedError(
          'User not authenticated or missing organization ID',
        );
      }

      const response = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/kb/record/${encodeURIComponent(recordId)}/restore`,
        HttpMethod.POST,
        req.headers as Record<string, string>,
      );

      handleConnectorResponse(
        response,
        res,
        'Restoring record',
        'Record not restored',
      );
    } catch (error: any) {
      next(handleBackendError(error, 'restore record'));
    }
  };

/**
 * Restore several deleted items; the answer lists the outcome for each id.
 */
export const restoreRecords =
  (appConfig: AppConfig) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    try {
      const { userId, orgId } = req.user || {};
      if (!userId || !orgId) {
        throw new UnauthorizedError(
          'User not authenticated or missing organization ID',
        );
      }
      const { recordIds } = req.body as { recordIds: string[] };

      const response = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/kb/records/restore`,
        HttpMethod.POST,
        req.headers as Record<string, string>,
        { recordIds },
      );

      handleConnectorResponse(
        response,
        res,
        'Restoring records',
        'Records not restored',
      );
    } catch (error: any) {
      next(handleBackendError(error, 'restore records'));
    }
  };

/**
 * One page of a collection's recently deleted items: what the caller may restore.
 * The connector service scopes it to the caller's org and role on the collection.
 */
export const listTrash =
  (appConfig: AppConfig) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    try {
      const { userId, orgId } = req.user || {};
      if (!userId || !orgId) {
        throw new UnauthorizedError(
          'User not authenticated or missing organization ID',
        );
      }
      const { kbId } = req.params as { kbId: string };
      const { page, limit, cursor } = req.query as {
        page?: string;
        limit?: string;
        cursor?: string;
      };
      const query = new URLSearchParams({ page: page ?? '1', limit: limit ?? '25' });
      if (cursor) query.set('cursor', cursor);

      const response = await executeConnectorCommand<{
        detail?: string;
        errorCode?: string;
      }>(
        `${appConfig.connectorBackend}/api/v1/kb/${encodeURIComponent(kbId)}/trash?${query.toString()}`,
        HttpMethod.GET,
        req.headers as Record<string, string>,
      );
      if (
        response.statusCode === 400 &&
        response.data?.errorCode === 'PAGE_BEYOND_LIMIT'
      ) {
        throw new HttpError(
          'PAGE_BEYOND_LIMIT',
          response.data.detail ?? 'Follow nextCursor to page further.',
          400,
        );
      }

      handleConnectorResponse(
        response,
        res,
        'Listing deleted items',
        'Deleted items not found',
      );
    } catch (error: any) {
      next(handleBackendError(error, 'load the recently deleted items'));
    }
  };

/**
 * Create permissions for multiple users on a knowledge base
 */
export const createKBPermission =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const { kbId } = req.params as { kbId: string };
      // Both lists are optional in the request validators, so a caller may
      // send only one of them. Treat a missing list as empty.
      const {
        userIds = [],
        teamIds = [],
        role,
      } = req.body as {
        userIds?: string[];
        teamIds?: string[];
        role?: string;
      };

      if (userIds.length === 0 && teamIds.length === 0) {
        throw new BadRequestError('User IDs or team IDs are required');
      }

      // Role is required only if users are provided (teams don't need roles)
      if (userIds.length > 0 && !role) {
        throw new BadRequestError('Role is required when adding users');
      }

      // Validate role only if it's provided (for users)
      if (role) {
        const validRoles = [
          'OWNER',
          'WRITER',
          'READER',
        ];
        if (!validRoles.includes(role)) {
          throw new BadRequestError(
            `Invalid role. Must be one of: ${validRoles.join(', ')}`,
          );
        }
      }

      const payload: { userIds: string[]; teamIds: string[]; role?: string } = {
        userIds: userIds,
        teamIds: teamIds,
      };
      // Only include role if it's provided (for users)
      if (role) {
        payload.role = role;
      }

      const response = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/kb/${encodeURIComponent(kbId)}/permissions`,
        HttpMethod.POST,
        req.headers as Record<string, string>,
        payload,
      );

      if (response.statusCode !== 200 && response.statusCode !== 201) {
        throw handleBackendError(response, 'create permissions');
      }

      const permissionResult = response.data as any;
      if (!permissionResult) {
        throw new NotFoundError('Failed to create permissions');
      }

      const { addedUsers, addedTeams, updatedUsers, ...shown } =
        permissionResult as Record<string, unknown>;
      const bucket = minuteBucket();
      void collectionShown(req, appConfig, kbId).then(async (shownAs) => {
        const notifyOf = (type: string, people: string[]): void =>
          notifyAccess(
            type,
            getCurrentOrgId(),
            people,
            req.user?.userId,
            { ...shownAs, bucket },
          );
        notifyOf(COLLECTION_SHARED, changedOr(addedUsers, userIds));
        notifyOf(COLLECTION_ACCESS_CHANGED, changedOr(updatedUsers, []));
        notifyOf(
          COLLECTION_SHARED,
          await resolveTeamUserIds(
            req,
            appConfig,
            changedOr(addedTeams, teamIds),
          ),
        );
      });

      res.status(201).json({
        kbId: kbId,
        permissionResult: shown,
      });
    } catch (error: any) {
      const handleError = handleBackendError(error, 'create permissions');
      next(handleError);
    }
  };

/**
 * Update a single user's permission on a knowledge base
 */
export const updateKBPermission =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const { kbId } = req.params as { kbId: string };
      // Both lists are optional in the request validators, so a caller may
      // send only one of them. Treat a missing list as empty.
      const {
        userIds = [],
        teamIds = [],
        role,
      } = req.body as {
        userIds?: string[];
        teamIds?: string[];
        role?: string;
      };

      if (userIds.length === 0 && teamIds.length === 0) {
        throw new BadRequestError('User IDs or team IDs are required');
      }

      if (!role) {
        throw new BadRequestError('Role is required');
      }

      const validRoles = [
        'OWNER',
        'WRITER',
        'READER',
      ];
      if (!validRoles.includes(role)) {
        throw new BadRequestError(
          `Invalid role. Must be one of: ${validRoles.join(', ')}`,
        );
      }

      const response = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/kb/${encodeURIComponent(kbId)}/permissions`,
        HttpMethod.PUT,
        req.headers as Record<string, string>,
        {
          userIds: userIds,
          teamIds: teamIds,
          role: role,
        },
      );

      if (response.statusCode !== 200) {
        throw handleBackendError(response, 'update permissions');
      }

      const updateResult = response.data as any;

      void collectionShown(req, appConfig, kbId).then((shownAs) => {
        notifyAccess(
          COLLECTION_ACCESS_CHANGED,
          getCurrentOrgId(),
          changedOr(
            (updateResult as Record<string, unknown> | undefined)?.changedUsers,
            userIds,
          ),
          req.user?.userId,
          shownAs,
        );
      });

      res.status(200).json({
        kbId: kbId,
        userIds: updateResult.userIds,
        teamIds: updateResult.teamIds,
        newRole: updateResult.newRole,
      });
    } catch (error: any) {
      const handleError = handleBackendError(error, 'update permissions');
      next(handleError);
    }
  };

/**
 * Remove a user's permission from a knowledge base
 */
export const removeKBPermission =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const { kbId } = req.params as { kbId: string };
      // Both lists are optional in the request validator, so a caller may
      // send only one of them. Treat a missing list as empty.
      const { userIds = [], teamIds = [] } = req.body as {
        userIds?: string[];
        teamIds?: string[];
      };

      if (userIds.length === 0 && teamIds.length === 0) {
        throw new BadRequestError('User IDs or team IDs are required');
      }

      const response = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/kb/${encodeURIComponent(kbId)}/permissions`,
        HttpMethod.DELETE,
        req.headers as Record<string, string>,
        {
          userIds: userIds,
          teamIds: teamIds,
        },
      );

      if (response.statusCode !== 200) {
        throw handleBackendError(response, 'remove permissions');
      }

      const removeResult = response.data as any;
      const bucket = minuteBucket();

      const removed = removeResult as Record<string, unknown> | undefined;
      void collectionShown(req, appConfig, kbId).then(async ({ name }) => {
        const notifyOf = (people: string[]): void =>
          notifyAccess(
            COLLECTION_ACCESS_REMOVED,
            getCurrentOrgId(),
            people,
            req.user?.userId,
            { subjectId: kbId, name, bucket },
          );
        notifyOf(changedOr(removed?.removedUsers, userIds));
        notifyOf(
          await resolveTeamUserIds(
            req,
            appConfig,
            changedOr(removed?.teamIds, teamIds),
          ),
        );
      });

      res.status(200).json({
        kbId: kbId,
        userIds: removeResult.userIds,
        teamIds: removeResult.teamIds,
      });
    } catch (error: any) {
      const handleError = handleBackendError(error, 'removing KB permissions');
      next(handleError);
    }
  };

/**
 * List all permissions for a knowledge base
 */
export const listKBPermissions =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const { kbId } = req.params as { kbId: string };

      const response = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/kb/${encodeURIComponent(kbId)}/permissions`,
        HttpMethod.GET,
        req.headers as Record<string, string>,
      );

      if (response.statusCode !== 200) {
        throw handleBackendError(response, 'list permissions');
      }

      const listResult = response.data as any;

      res.status(200).json({
        kbId: kbId,
        permissions: listResult.permissions,
        totalCount: listResult.totalCount,
      });
    } catch (error: any) {
      const handleError = handleBackendError(error, 'list permissions');
      next(handleError);
    }
  };

/** Request headers the stream proxy passes to the connector service, which judges them after its access checks. */
const RECORD_STREAM_FORWARDED_HEADERS: Array<[string, string]> = [
  ['if-none-match', 'If-None-Match'],
  ['range', 'Range'],
  ['if-range', 'If-Range'],
  ['x-record-content-open', 'X-Record-Content-Open'],
];

/** Response headers of the connector service's answer that the gateway passes on to the client. */
const RECORD_STREAM_RELAYED_HEADERS = [
  'etag',
  'cache-control',
  'accept-ranges',
  'content-range',
];

/**
 * A refusal of the record stream. It is written without `res.json`, because Express derives an
 * `ETag` from a JSON body and a refusal must carry no validator; it is never cacheable.
 */
function refuseRecordStream(
  res: Response,
  status: number,
  error: string | { reasonCode?: string; message?: string },
): void {
  res.status(status);
  res.setHeader('Cache-Control', 'no-store');
  res.setHeader('Content-Type', 'application/json');
  res.end(JSON.stringify({ error }));
}

/**
 * Relays an upstream byte stream to the client: the connector service's record stream, or storage's file for a
 * download link. Status, validators and ranges, length and the untrusted-content headers, then `headers`, then the body.
 */
function relayRecordStream(
  response: AxiosResponse,
  res: Response,
  headers: Record<string, string> = {},
): void {
  if (res.destroyed) {
    // The client left while the upstream was answering: the body has nobody to go to.
    (response.data as { destroy?: () => void }).destroy?.();
    return;
  }
  const upstreamHeaders = response.headers as Record<string, unknown>;
  for (const name of RECORD_STREAM_RELAYED_HEADERS) {
    const value = upstreamHeaders[name];
    if (typeof value === 'string' && value.length > 0) {
      res.set(name, value);
    }
  }
  if (response.status === 304) {
    (response.data as { destroy?: () => void }).destroy?.();
    res.status(304).end();
    return;
  }
  // A 206 or 416 is relayed; no status (a stubbed upstream) stays 200, since res.status(undefined) fails the reply.
  if (response.status > 200) {
    res.status(response.status);
  }
  const contentLength = upstreamHeaders['content-length'];
  if (typeof contentLength === 'string' && contentLength.length > 0) {
    res.set('Content-Length', contentLength);
  }

  // A record is someone's file or an agent's artifact: never a page at this origin (SEC-FS-04).
  const contentType = response.headers['content-type'];
  const contentDisposition = response.headers['content-disposition'];
  setUntrustedContentHeaders(
    (name, value) => res.set(name, value),
    contentType ? String(contentType) : undefined,
    contentDisposition ? String(contentDisposition) : undefined,
  );

  for (const [name, value] of Object.entries(headers)) {
    res.set(name, value);
  }
  // Pipe the streaming response directly to the client
  response.data.pipe(res);
  // A client that leaves (an aborted preview, a range reader that got a 200) must not leave the upstream read open.
  releaseOnClientClose(res, response.data);

  // Handle any errors in the stream
  response.data.on('error', (error: any) => {
    if (axios.isCancel(error) || res.destroyed) {
      // The client left on purpose and the abort signal tore the upstream stream down: not a failure.
      logger.debug('Client left while proxying record buffer');
      return;
    }
    // The connector's stream broke: not our failure, and with headers out this is the request's only line.
    logger.warn('Stream error while proxying record buffer', { error });
    if (!res.headersSent) {
      try {
        res.status(500).end('Error streaming data');
      } catch (e) {
        logger.debug('Failed to send stream error response to client', {
          error: e,
        });
      }
      return;
    }
    // Headers are already out, so the status cannot be corrected. Destroy
    // the socket so the client sees a truncated transfer rather than
    // silently saving a partial file as if it were complete.
    res.destroy(error);
  });
}

export const getRecordBuffer =
  (connectorUrl: string) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const { recordId } = req.params as { recordId: string };
      const { userId, orgId } = req.user || {};
      const { convertTo, version, textLayer } = req.query as {
        convertTo: string;
        version?: string;
        textLayer?: string;
      };
      if (!userId || !orgId) {
        throw new BadRequestError('User authentication is required');
      }

      const queryParams = new URLSearchParams();
      if (convertTo) {
        queryParams.append('convertTo', convertTo);
      }
      if (version !== undefined) {
        // Already validated as `^\d+$` by getRecordByIdSchema.
        queryParams.append('version', version);
      }
      if (textLayer === 'true') {
        queryParams.append('textLayer', 'true');
      }
      const forwarded: Record<string, string> = {
        Authorization: req.headers.authorization as string,
        'Content-Type': 'application/json',
      };
      // The validator is the connector service's to judge, after its access checks.
      for (const [incoming, outgoing] of RECORD_STREAM_FORWARDED_HEADERS) {
        const value = req.headers[incoming];
        if (typeof value === 'string' && value.length > 0) {
          forwarded[outgoing] = value;
        }
      }
      const headers = injectRequestHeaders(forwarded);

      // Make request to FastAPI backend. The request is cancelled when the client leaves before it answers.
      const clientGone = abortOnClientClose(res);
      const response = await axios.get(
        `${connectorUrl}/api/v1/stream/record/${encodeURIComponent(recordId)}?${queryParams.toString()}`,
        {
          responseType: 'stream',
          headers,
          signal: clientGone,
          // A 304 is an answer, not a failure.
          validateStatus: (status) =>
            (status >= 200 && status < 300) || status === 304,
        },
      );

      relayRecordStream(response, res);
    } catch (error: any) {
      if (axios.isCancel(error)) {
        // The client left before the upstream answered; there is nobody to answer.
        return;
      }
      if (!res.headersSent) {
        const upstream = error.response as
          | {
              status: number;
              headers?: Record<string, unknown>;
              data: NodeJS.ReadableStream;
            }
          | undefined;
        if (upstream) {
          // A string, or the connector's `{reasonCode, message}` (e.g. converter_unavailable), relayed as is so the
          // web app can offer the original file instead of a broken preview.
          let errorMessage: string | { reasonCode?: string; message?: string } =
            'Error from AI backend';
          try {
            const chunks: Buffer[] = [];
            await new Promise<void>((resolve, reject) => {
              upstream.data.on('data', (chunk: Buffer) => chunks.push(chunk));
              upstream.data.on('end', resolve);
              upstream.data.on('error', reject);
            });
            const body = Buffer.concat(chunks).toString('utf8');
            const parsed = JSON.parse(body);
            errorMessage = parsed.detail || parsed.error || body;
          } catch {
            // The parse error's message quotes the body.
            logger.debug('Failed to parse error response from AI backend');
          }
          // Relayed as the connector service answered it, with no line of its own (#6348).
          const upstreamStatus = upstream.status;
          // A 429 is only actionable with the source's own backoff hint, which
          // the connector service put on the response for us to relay.
          const retryAfter = upstream.headers?.['retry-after'];
          if (typeof retryAfter === 'string' && retryAfter.length > 0) {
            res.set('Retry-After', retryAfter);
          }
          const contentRange: unknown = upstream.headers?.['content-range'];
          if (upstreamStatus === 416 && typeof contentRange === 'string') {
            res.set('Content-Range', contentRange);
          }
          refuseRecordStream(res, upstreamStatus, errorMessage);
          return;
        }
        // No answer: a timeout or an unreachable connector service is answered as the error middleware answers it.
        const unanswered = unansweredKind(error);
        if (unanswered === null) {
          logger.error('Error fetching record buffer', { error });
        }
        // Don't throw here to avoid uncaughtException shutdown during streams
        refuseRecordStream(
          res,
          unanswered === 'timeout'
            ? 504
            : unanswered === 'unavailable'
              ? 503
              : 500,
          'Failed to retrieve record data',
        );
        return;
      }
      const handleError = handleBackendError(error, 'get record buffer');
      next(handleError);
    }
  };

/** How long a download link works: a signed S3/Azure link and a local token link alike. */
export const RECORD_DOWNLOAD_LINK_TTL_SECONDS = 300;

/** The org's storage type as storage itself reads it; undefined means local. */
export type StorageTypeOf = (orgId: string) => Promise<string | undefined>;

interface RecordDownloadClaims {
  orgId?: unknown;
  userId?: unknown;
  recordId?: unknown;
  documentId?: unknown;
  fileName?: unknown;
}

/**
 * A link the browser saves a record's file from, or `{url: null}` when it should read the stream route as before.
 * The connector service decides access and whether the record is a stored upload, and for S3/Azure has storage sign a
 * link; a local file gets a token link to `downloadRecordWithToken`. No link is issued without that service's answer.
 */
export const getRecordDownloadLink =
  (appConfig: AppConfig, storageTypeOf: StorageTypeOf) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const { recordId } = req.params as { recordId: string };
      const { userId, orgId } = (req.user ?? {}) as {
        userId?: string;
        orgId?: string;
      };
      if (!userId || !orgId) {
        throw new BadRequestError('User authentication is required');
      }
      res.set('Cache-Control', 'no-store');
      const storageType = await storageTypeOf(orgId);
      // Unset means local, as storage reads it.
      const local =
        storageType === undefined ||
        storageType === '' ||
        storageType === (StorageVendor.Local as string);
      // Off, a bucket link is never issued, so the access check is left to the stream route alone.
      if (!local && !kbDirectDownloadEnabled()) {
        res.json({ url: null });
        return;
      }
      const { version } = req.query as { version?: string };
      // Already validated as `^\d+$` by getRecordByIdSchema.
      const query = version !== undefined ? `?version=${version}` : '';
      const response = await executeConnectorCommand<
        RecordDownloadClaims & { url?: unknown; localFile?: unknown }
      >(
        `${appConfig.connectorBackend}/api/v1/stream/record/${encodeURIComponent(recordId)}/download-link${query}`,
        HttpMethod.GET,
        req.headers as Record<string, string>,
      );
      if (response.statusCode < 200 || response.statusCode >= 300) {
        throw handleBackendError(response, 'get a download link');
      }
      const { url, documentId, fileName, localFile } = response.data ?? {};
      // A bucket link only where this request found bucket storage with the switch on (checked above), never on its say-so.
      if (typeof url === 'string' && !local) {
        res.json({ url });
        return;
      }
      // A token link only when both reads found local storage (the service checked the file there): storage switched
      // between the two reads gets the stream.
      if (local && localFile === true && typeof documentId === 'string') {
        const name =
          typeof fileName === 'string'
            ? downloadNameToSend(fileName)
            : undefined;
        const token = signUserActionToken(
          {
            orgId,
            userId,
            recordId,
            documentId,
            ...(name !== undefined && { fileName: name }),
            scopes: [TokenScopes.RECORD_DOWNLOAD],
          },
          appConfig.scopedJwtSecret,
          { expiresIn: RECORD_DOWNLOAD_LINK_TTL_SECONDS },
        );
        // In the query, not the path: the access line leaves the query out and every logged URL has `token` redacted.
        res.json({
          url: `/api/v1/knowledgeBase/record/${encodeURIComponent(recordId)}/download?token=${encodeURIComponent(token)}`,
        });
        return;
      }
      res.json({ url: null });
    } catch (error) {
      next(handleBackendError(error, 'get a download link'));
    }
  };

/**
 * Serves a local file to whoever holds an unexpired link from `getRecordDownloadLink`. Like a bucket's signed link,
 * the token (one record and file, its user and org, 300 s, signed with the user-action key) is its whole authority.
 * The bytes stream from storage's internal route, ranges included; nothing holds the whole file.
 */
export const downloadRecordWithToken = (
  appConfig: AppConfig,
  keyValueStoreService: KeyValueStoreService,
) => {
  // Built on first use: the router is also assembled where no keys are configured (tests, tools).
  let tokens: AuthTokenService | undefined;
  return async (
    req: Request,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      tokens ??= new AuthTokenService(
        appConfig.jwtSecret,
        appConfig.scopedJwtSecret,
      );
      const claims: RecordDownloadClaims = await tokens.verifyUserActionToken(
        typeof req.query.token === 'string' ? req.query.token : '',
        TokenScopes.RECORD_DOWNLOAD,
      );
      const { orgId, userId, documentId, fileName } = claims;
      if (
        claims.recordId !== req.params.recordId ||
        typeof orgId !== 'string' ||
        typeof userId !== 'string' ||
        typeof documentId !== 'string'
      ) {
        throw new UnauthorizedError(
          'This download link is not valid. Download the file again for a new link.',
        );
      }
      const storageUrl = await storedServiceEndpoint(
        keyValueStoreService,
        'storage',
        appConfig.storage.endpoint,
      );
      // A resume sends If-Range with the tag it saw: storage answers the whole file once that file changed.
      const { range, 'if-range': ifRange } = req.headers;
      const response = await axios.get(
        `${storageUrl}/api/v1/document/internal/${encodeURIComponent(documentId)}/download`,
        {
          params: typeof fileName === 'string' ? { fileName } : {},
          headers: {
            Authorization: `Bearer ${scopedStorageServiceJwtGenerator(orgId, appConfig.scopedJwtSecret, userId)}`,
            ...(typeof range === 'string' && { Range: range }),
            ...(typeof ifRange === 'string' && { 'If-Range': ifRange }),
          },
          responseType: 'stream',
          signal: abortOnClientClose(res),
          validateStatus: (status) =>
            status === 200 || status === 206 || status === 416,
        },
      );
      relayRecordStream(response, res, {
        'Cache-Control': 'no-store',
        'Referrer-Policy': 'no-referrer',
      });
    } catch (error) {
      if (axios.isCancel(error)) {
        // The client left before storage answered; there is nobody to answer.
        return;
      }
      // Storage's refusal body is an unread stream: release its connection now rather than at garbage collection.
      (
        error as { response?: { data?: { destroy?: () => void } } } | undefined
      )?.response?.data?.destroy?.();
      next(
        handleBackendError(error, 'download the file', {
          credential: 'service',
        }),
      );
    }
  };
};

/**
 * Move a record (file or folder) to a different location within the same KB.
 */
export const moveRecord =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const { userId } = req.user || {};
      const { kbId, recordId } = req.params as {
        kbId: string;
        recordId: string;
      };
      const { newParentId } = req.body;

      if (!userId) {
        throw new UnauthorizedError('User authentication required');
      }

      const response = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/kb/${encodeURIComponent(kbId)}/record/${encodeURIComponent(recordId)}/move`,
        HttpMethod.PUT,
        req.headers as Record<string, string>,
        { newParentId },
      );

      handleConnectorResponse(
        response,
        res,
        'Moving record',
        'Record not found',
      );
    } catch (error: any) {
      const handleError = handleBackendError(error, 'move record');
      next(handleError);
    }
  };
