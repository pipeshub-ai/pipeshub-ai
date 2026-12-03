import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import { ServiceUnavailableError } from '../../../libs/errors/http.errors';
import { executeConnectorCommand } from '../../tokens_manager/utils/connector.utils';
import type { AppConfig } from '../../tokens_manager/config/config';
import { AuthTokenService } from '../../../libs/services/authtoken.service';
import { TokenScopes } from '../../../libs/enums/token-scopes.enum';
import type { KnowledgeLimit } from '../types/oauth.types';

/** The ids in a limit that an account cannot open, in the limit's order. */
export type FindUnreachableLimitIds = (
  accountId: string,
  orgId: string,
  limit: KnowledgeLimit,
) => Promise<string[]>;

const NODE_TYPES = {
  apps: 'app',
  recordGroups: 'recordGroup',
  records: 'record',
} as const;

// A limit holds at most MAX_KNOWLEDGE_LIMIT_IDS (50) ids; ten at a time keeps
// one save from queueing fifty requests on the connector service at once.
const CONCURRENCY = 10;

/**
 * Asks the knowledge hub, as the account, for each node a limit names. The
 * picker only offers what the account can see, but the API takes any id, and
 * a delegated token reaches whatever its limit names that the person can see.
 * So an id the account cannot open would let a token acting as a person see
 * more than the account could; the hub's constant 404 for "not yours or not
 * there" is the answer that matters, and anything else is not a verdict.
 */
export function unreachableLimitIdsVia(
  connectorBackend: string,
  mintBrowseToken: (userId: string, orgId: string) => string,
): FindUnreachableLimitIds {
  return async (accountId, orgId, limit) => {
    const headers = {
      authorization: `Bearer ${mintBrowseToken(accountId, orgId)}`,
    };
    const nodes = (
      Object.keys(NODE_TYPES) as Array<keyof typeof NODE_TYPES>
    ).flatMap((key) => limit[key].map((id) => ({ type: NODE_TYPES[key], id })));

    const unreachable: string[] = [];
    for (let i = 0; i < nodes.length; i += CONCURRENCY) {
      const answers = await Promise.all(
        nodes.slice(i, i + CONCURRENCY).map(async ({ type, id }) => {
          const response = await executeConnectorCommand(
            `${connectorBackend}/api/v1/knowledge-hub/nodes/${type}/${encodeURIComponent(id)}?limit=1&flattened=false`,
            HttpMethod.GET,
            headers,
          );
          return { id, status: response.statusCode };
        }),
      );
      answers.forEach(({ id, status }) => {
        if (status === 404) {
          unreachable.push(id);
        } else if (status < 200 || status >= 300) {
          throw new ServiceUnavailableError(
            'Could not check what this service account can see. Try again.',
          );
        }
      });
    }
    return unreachable;
  };
}

/**
 * Mints a two-minute token that only the knowledge hub's browse routes take,
 * to browse as an account.
 */
export function browseTokenMinter(
  appConfig: Pick<AppConfig, 'jwtSecret' | 'scopedJwtSecret'>,
): (userId: string, orgId: string) => string {
  return (userId, orgId) =>
    new AuthTokenService(
      appConfig.jwtSecret,
      appConfig.scopedJwtSecret,
    ).generateScopedToken(
      { userId, orgId, scopes: [TokenScopes.KNOWLEDGE_HUB_BROWSE] },
      '2m',
    );
}

/** unreachableLimitIdsVia, on this server's connector service. */
export function unreachableLimitIdsFor(
  appConfig: Pick<
    AppConfig,
    'connectorBackend' | 'jwtSecret' | 'scopedJwtSecret'
  >,
): FindUnreachableLimitIds {
  return unreachableLimitIdsVia(
    appConfig.connectorBackend,
    browseTokenMinter(appConfig),
  );
}
