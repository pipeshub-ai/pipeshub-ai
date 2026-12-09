import { Request, Response, NextFunction } from 'express';
import { ValidationError } from '../../../libs/errors/validation.error';
import { Logger } from '../../../libs/services/logger.service';
import { OAuthErrorResponse } from '../types/oauth.types';
import { logOAuthRefusal } from '../utils/oauth-failure';
import { markRequestError } from '../../../libs/middlewares/access-log.middleware';

const logger = Logger.getInstance({ service: 'OAuth Provider' });

type OAuthEndpoint =
  'token' | 'revoke' | 'introspect' | 'register' | 'device_authorization';

interface SchemaRefusal {
  error: string;
  status: 400 | 401;
}

const INVALID_REQUEST: SchemaRefusal = {
  error: 'invalid_request',
  status: 400,
};

const refused = (err: ValidationError, ...fields: string[]): boolean =>
  err.errors.some((e) =>
    fields.some((f) => e.field === f || e.field.startsWith(`${f}.`)),
  );

/** Each endpoint's own RFC code for a body its schema refuses. */
const REFUSAL_OF: Record<
  OAuthEndpoint,
  (err: ValidationError, req: Request) => SchemaRefusal
> = {
  // RFC 6749 §5.2: a grant_type we do not know is unsupported; a missing one is an invalid request.
  token: (err, req) => {
    const grantType = (req.body as { grant_type?: unknown } | undefined)
      ?.grant_type;
    return refused(err, 'body.grant_type') &&
      typeof grantType === 'string' &&
      grantType !== ''
      ? { error: 'unsupported_grant_type', status: 400 }
      : INVALID_REQUEST;
  },
  revoke: () => INVALID_REQUEST,
  device_authorization: () => INVALID_REQUEST,
  // RFC 7662 §2.1: the caller must authenticate, so a refused client credential is the client's 401.
  introspect: (err) =>
    refused(err, 'body.client_id', 'body.client_secret')
      ? { error: 'invalid_client', status: 401 }
      : INVALID_REQUEST,
  // RFC 7591 §3.2.2
  register: (err) =>
    refused(err, 'body.redirect_uris')
      ? { error: 'invalid_redirect_uri', status: 400 }
      : { error: 'invalid_client_metadata', status: 400 },
};

/**
 * OAuth endpoints answer in the RFC body, which OAuth clients parse, so a
 * request the schema rejects must not fall through to the generic
 * `{ code, message }` error handler. Mount it after the endpoint's handler.
 */
export const oauthValidationErrorHandler =
  (endpoint: OAuthEndpoint) =>
  (err: unknown, req: Request, res: Response, next: NextFunction): void => {
    if (!(err instanceof ValidationError)) {
      next(err);
      return;
    }
    const { error, status } = REFUSAL_OF[endpoint](err, req);
    // A refused client credential is the caller's bad request, not an expired session (as the controller marks it).
    if (status === 401) markRequestError(res, 'bad_request');
    const body: OAuthErrorResponse = { error, error_description: err.message };
    // This handler answers, so the error middleware writes no line: name the refusal here.
    logOAuthRefusal(logger, body.error, err.errors);
    res.status(status).json(body);
  };
