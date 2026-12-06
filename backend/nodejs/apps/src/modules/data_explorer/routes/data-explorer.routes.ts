import {
  NextFunction,
  Request,
  RequestHandler,
  Response,
  Router,
} from 'express';
import { Container } from 'inversify';
import { promisify } from 'util';
import { gzip } from 'zlib';
import { AuthMiddleware } from '../../../libs/middlewares/auth.middleware';
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { requireScopes } from '../../../libs/middlewares/require-scopes.middleware';
import { createKeyedRateLimiter } from '../../../libs/middlewares/rate-limit.middleware';
import { OAuthScopeNames } from '../../../libs/enums/oauth-scopes.enum';
import { AIServiceCommand } from '../../../libs/commands/ai_service/ai.service.command';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import { handleBackendError } from '../../../libs/errors/backend-error';
import { PreconditionFailedError } from '../../../libs/errors/http.errors';
import { Logger } from '../../../libs/services/logger.service';
import { AppConfig } from '../../tokens_manager/config/config';
import { userAdminCheck } from '../../user_management/middlewares/userAdminCheck';
import { dataExplorerEnabled } from '../switch';

export { dataExplorerEnabled };

const gzipAsync = promisify(gzip);
const TIMEOUT_MS = 20_000;
const GZIP_MIN_BYTES = 1024;
export const SESSION_HEADER = 'x-data-explorer-session';
/** Reads per user per minute: enough to click around a graph, too few to walk a whole store. */
export const READS_PER_MINUTE = 240;

const logger = Logger.getInstance({ service: 'DataExplorer' });

const noStore = (_req: Request, res: Response, next: NextFunction): void => {
  res.setHeader('Cache-Control', 'private, no-store');
  next();
};

async function relay(
  appConfig: AppConfig,
  req: AuthenticatedUserRequest,
  method: HttpMethod,
  path: string,
  operation: string,
): Promise<unknown> {
  const session = req.headers[SESSION_HEADER];
  let response: { statusCode: number; data?: Record<string, unknown> };
  try {
    response = await new AIServiceCommand<Record<string, unknown>>({
      uri: `${appConfig.aiBackend}/api/v1/data-explorer${path}`,
      method,
      headers: {
        Authorization: req.headers.authorization ?? '',
        'Content-Type': 'application/json',
        ...(typeof session === 'string'
          ? { 'X-Data-Explorer-Session': session }
          : {}),
      },
      ...(method === HttpMethod.POST
        ? { body: (req.body ?? {}) as unknown }
        : {}),
      timeoutMs: TIMEOUT_MS,
      maxAttempts: 1,
    }).execute();
  } catch (error) {
    throw handleBackendError(error, operation);
  }
  if (response.statusCode === 412) {
    // No explorer session: kept a 412 with the service's words whatever the generic mapping does with a 412, since
    // the page asks for a session on it (a 401 would send the browser to renew the login instead).
    const detail = response.data?.detail;
    throw new PreconditionFailedError(
      typeof detail === 'string'
        ? detail
        : 'Start a data explorer session first.',
    );
  }
  if (response.statusCode >= 400) {
    throw handleBackendError(
      { response: { status: response.statusCode, data: response.data } },
      operation,
    );
  }
  return response.data;
}

async function send(req: Request, res: Response, data: unknown): Promise<void> {
  const json = JSON.stringify(data ?? {});
  res.status(200).type('application/json').setHeader('Vary', 'Accept-Encoding');
  if (
    Buffer.byteLength(json) >= GZIP_MIN_BYTES &&
    req.acceptsEncodings('gzip') === 'gzip'
  ) {
    res.setHeader('Content-Encoding', 'gzip');
    res.send(await gzipAsync(json));
    return;
  }
  res.send(json);
}

/**
 * The data explorer: an org admin's read-only, time-boxed view of the org's raw
 * stored data. Node checks the caller (admin, scope, rate); the query service checks
 * them again, plus the explorer session, and does every read.
 */
/**
 * `options.access` decides who may use the explorer once signed in with the scope; the app passes the edition's
 * (`dataExplorerAccess` in config.ts), which in this build is any admin of the request's org.
 */
export function createDataExplorerRouter(
  container: Container,
  { access = userAdminCheck }: { access?: RequestHandler } = {},
): Router {
  const router = Router();
  const authMiddleware = container.get<AuthMiddleware>('AuthMiddleware');
  const appConfig = container.get<AppConfig>('AppConfig');

  router.use(
    noStore,
    authMiddleware.authenticate.bind(authMiddleware),
    requireScopes(OAuthScopeNames.DATA_EXPLORER_READ),
    access,
    createKeyedRateLimiter(logger, {
      prefix: 'data-explorer',
      maxRequestsPerMinute: READS_PER_MINUTE,
      message: 'Too many data explorer reads. Wait a minute.',
      shared: true,
    }),
  );

  const route = (method: HttpMethod, path: string, operation: string): void => {
    const handler = async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await send(
          req,
          res,
          await relay(appConfig, req, method, path, operation),
        );
      } catch (error) {
        next(error);
      }
    };
    if (method === HttpMethod.GET) router.get(path, handler);
    else router.post(path, handler);
  };

  route(HttpMethod.GET, '/status', 'Reading the data explorer status');
  route(HttpMethod.POST, '/session', 'Starting a data explorer session');
  route(HttpMethod.POST, '/graph/schema', 'Reading the graph collections');
  route(HttpMethod.POST, '/graph/search', 'Searching the graph');
  route(HttpMethod.POST, '/graph/node', 'Reading the graph node');
  route(HttpMethod.POST, '/graph/expand', 'Expanding the graph node');

  return router;
}
