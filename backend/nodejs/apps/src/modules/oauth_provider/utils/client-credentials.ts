import { Request } from 'express';
import {
  InvalidClientError,
  InvalidRequestError,
} from '../../../libs/errors/oauth.errors';

// eslint-disable-next-line no-control-regex
const CONTROL_CHARACTER = /[\u0000-\u001f\u007f]/;

export interface ClientCredentials {
  clientId?: string;
  clientSecret?: string;
}

/**
 * The client's credentials for the token, revoke and introspect endpoints: from
 * `Authorization: Basic` (client_secret_basic) when it is sent, else from the body
 * (client_secret_post). RFC 6749 §2.3 allows one method per request, so a body
 * value that disagrees with the header is refused as `invalid_request`.
 */
export const clientCredentials = (req: Request): ClientCredentials => {
  const body = (req.body ?? {}) as {
    client_id?: string;
    client_secret?: string;
  };
  const fromBody = {
    clientId: body.client_id,
    clientSecret: body.client_secret,
  };
  // eslint-disable-next-line @typescript-eslint/no-unnecessary-condition -- a hand-built request may carry no headers
  const header = req.headers?.authorization;
  // RFC 9110 §11.1: the scheme name is case-insensitive.
  if (!header || !/^basic /i.test(header)) return fromBody;

  const decoded = Buffer.from(header.substring(6), 'base64').toString('utf-8');
  const colonIndex = decoded.indexOf(':');
  if (colonIndex === -1) return fromBody;
  // RFC 6749 §2.3.1: both halves are form-urlencoded, so a metadata document URL can be a client_id.
  const formDecode = (value: string): string => {
    try {
      return decodeURIComponent(value.replace(/\+/g, ' '));
    } catch {
      throw new InvalidClientError('Malformed Authorization header');
    }
  };
  const clientId = formDecode(decoded.substring(0, colonIndex));
  const clientSecret = formDecode(decoded.substring(colonIndex + 1));

  // The header is not schema-checked: refuse what the body schema refuses, before any store read.
  if (
    CONTROL_CHARACTER.test(clientId) ||
    CONTROL_CHARACTER.test(clientSecret)
  ) {
    throw new InvalidClientError(
      'Client credentials must not contain control characters',
    );
  }
  if (
    (body.client_id !== undefined && body.client_id !== clientId) ||
    (body.client_secret !== undefined && body.client_secret !== clientSecret)
  ) {
    throw new InvalidRequestError(
      'Client credentials in the Authorization header and the body do not match',
    );
  }
  return { clientId, clientSecret };
};
