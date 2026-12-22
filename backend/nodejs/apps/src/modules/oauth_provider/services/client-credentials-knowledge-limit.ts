import { ForbiddenError } from '../../../libs/errors/http.errors';
import { UnauthorizedClientError } from '../../../libs/errors/oauth.errors';
import { KnowledgeLimit } from '../types/oauth.types';
import {
  knowledgeLimitSize,
  sameKnowledgeLimit,
} from '../types/knowledge_limit';

export const CLIENT_CREDENTIALS_KNOWLEDGE_LIMIT_UNAVAILABLE_MESSAGE =
  'An application that uses client_credentials cannot be given a knowledge ' +
  'limit. Remove the limit, or leave the one it already has unchanged.';

export const CLIENT_CREDENTIALS_TOKEN_WITH_LIMIT_MESSAGE =
  'This application has a knowledge limit, which client_credentials tokens ' +
  'cannot carry. Remove the limit from the application to get a token.';

export const CLIENT_CREDENTIALS_UNREADABLE_LIMIT_MESSAGE =
  "This application's knowledge limit could not be read. Remove the limit " +
  'from the application, or save it again, to get a token.';

export const CLIENT_CREDENTIALS_GAIN_WITH_UNREADABLE_LIMIT_MESSAGE =
  "This application's knowledge limit could not be read. Remove the limit " +
  'in the same save that allows client_credentials.';

/** The account an application's client_credentials tokens act as, once saved. */
export interface ClientCredentialsSaveContext {
  orgId: string;
  identityUserId: string;
  /** Whether this save points the application at a different account. */
  identityChanged: boolean;
}

/** What an application that uses client_credentials does with a knowledge limit. */
export interface ClientCredentialsKnowledgeLimit {
  /**
   * Rejects when the application may not be saved with `next`. `previous` is
   * the stored limit, and `hadClientCredentials` whether the stored
   * application already allowed the grant.
   */
  checkSave(
    next: KnowledgeLimit | undefined,
    previous: KnowledgeLimit | undefined,
    hadClientCredentials: boolean,
    context: ClientCredentialsSaveContext,
  ): Promise<void>;
  /**
   * The limit a client_credentials token carries, given the stored one;
   * throws when no token may be issued. `stored` is absent (everything) or
   * names at least one item: a stored limit that cannot be read is refused
   * before this runs.
   */
  tokenLimit(stored: KnowledgeLimit | undefined): KnowledgeLimit | undefined;
}

/**
 * The default: no knowledge limit for client_credentials. A limit stored
 * before may stay unchanged or be removed, and while it is stored the app gets
 * no token, so the token never reaches more than the stored limit allows.
 */
export const clientCredentialsKnowledgeLimitDefault: ClientCredentialsKnowledgeLimit =
  {
    checkSave(next, previous, hadClientCredentials) {
      if (
        knowledgeLimitSize(next) > 0 &&
        (!hadClientCredentials || !sameKnowledgeLimit(next, previous))
      ) {
        return Promise.reject(
          new ForbiddenError(
            CLIENT_CREDENTIALS_KNOWLEDGE_LIMIT_UNAVAILABLE_MESSAGE,
          ),
        );
      }
      return Promise.resolve();
    },
    tokenLimit(stored) {
      if (knowledgeLimitSize(stored) > 0) {
        throw new UnauthorizedClientError(
          CLIENT_CREDENTIALS_TOKEN_WITH_LIMIT_MESSAGE,
        );
      }
      return undefined;
    },
  };

let current: ClientCredentialsKnowledgeLimit =
  clientCredentialsKnowledgeLimitDefault;

export function clientCredentialsKnowledgeLimit(): ClientCredentialsKnowledgeLimit {
  return current;
}

export function setClientCredentialsKnowledgeLimit(
  impl: ClientCredentialsKnowledgeLimit,
): void {
  current = impl;
}
