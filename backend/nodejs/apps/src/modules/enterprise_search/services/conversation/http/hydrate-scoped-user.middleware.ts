import { NextFunction, RequestHandler, Response } from 'express';
import {
  AuthenticatedServiceRequest,
  AuthenticatedUserRequest,
} from '../../../../../libs/middlewares/types';
import { KeyValueStoreService } from '../../../../../libs/services/keyValueStore.service';
import { AppConfig } from '../../../../tokens_manager/config/config';
import { hydrateScopedRequestAsUser } from '../../../utils/scoped-request';

/**
 * Runs `gate` as the scoped-token caller, then puts the request back. For an upload: the stand-in token lives a
 * minute, so the handler must mint its own after the files have arrived, not reuse one from before them.
 */
export function gateAsScopedUser(
  hydrate: RequestHandler,
  gate: RequestHandler,
): RequestHandler {
  return (req, res, next) => {
    const request = req as AuthenticatedUserRequest;
    const { user } = request;
    const { authorization } = req.headers;
    void hydrate(req, res, (hydrationError?: unknown) => {
      if (hydrationError) {
        next(hydrationError);
        return;
      }
      void gate(req, res, (gateError?: unknown) => {
        request.user = user;
        req.headers.authorization = authorization;
        next(gateError);
      });
    });
  };
}

/** Puts the scoped-token caller on `req.user` before the guard runs; the handler-side hydration then returns early. */
export function hydrateScopedUser(
  appConfig: AppConfig,
  keyValueStoreService?: KeyValueStoreService,
): RequestHandler {
  return async (
    req: AuthenticatedUserRequest | AuthenticatedServiceRequest,
    _res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      await hydrateScopedRequestAsUser(req, appConfig, keyValueStoreService);
      next();
    } catch (error) {
      next(error);
    }
  };
}
