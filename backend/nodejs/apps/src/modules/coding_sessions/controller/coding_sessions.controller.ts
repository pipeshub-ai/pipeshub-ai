/**
 * Coding sessions controller
 *
 * Forwards an upload to the Python connectors service
 * (`backend/python/app/api/routes/coding_sessions.py`). The caller's token goes
 * with it: the organisation and user are read from it there, never from the
 * request.
 */

import { NextFunction, Response } from 'express';

import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import { UnauthorizedError } from '../../../libs/errors/http.errors';
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { AppConfig } from '../../tokens_manager/config/config';
import {
  executeConnectorCommand,
  handleBackendError,
  handleConnectorResponse,
} from '../../tokens_manager/utils/connector.utils';

// The first upload of a long session stores a few dozen records, one after another.
export const CODING_SESSIONS_PROXY_TIMEOUT_MS = 180_000;

const FORWARDED_HEADERS = [
  'authorization',
  'x-request-id',
  'x-correlation-id',
  'accept-language',
] as const;

export const uploadCodingSession =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    const action = 'Store coding session';
    try {
      const userId = req.user?.userId as unknown;
      if (typeof userId !== 'string' || userId === '') {
        throw new UnauthorizedError('User authentication required');
      }
      const headers: Record<string, string> = {};
      for (const name of FORWARDED_HEADERS) {
        const value = req.headers[name];
        if (typeof value === 'string') headers[name] = value;
      }
      const response = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/coding-sessions/${encodeURIComponent(String(req.params.sessionId))}`,
        HttpMethod.PUT,
        headers,
        req.body,
        { timeoutMs: CODING_SESSIONS_PROXY_TIMEOUT_MS, retries: 1 },
      );
      handleConnectorResponse(response, res, action, `${action} failed`);
    } catch (error: unknown) {
      next(handleBackendError(error, action));
    }
  };
