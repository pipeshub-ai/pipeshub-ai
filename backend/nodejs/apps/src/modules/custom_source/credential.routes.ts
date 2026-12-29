/**
 * The push credential of a custom source: a service account of its own and a
 * `client_credentials` client holding the push scope. Who may manage it and which
 * client the source accepts, the connectors service decides; it is asked before
 * anything is made or removed, with the caller's own token.
 */
import {
  Request,
  RequestHandler,
  Response,
  NextFunction,
  Router,
} from 'express';
import { z } from 'zod';
import { currentOrgContext } from '../../libs/context/orgContext';
import { handleBackendError } from '../../libs/errors/backend-error';
import {
  BadRequestError,
  ConflictError,
  ForbiddenError,
  NotFoundError,
  ServiceUnavailableError,
} from '../../libs/errors/http.errors';
import {
  AuthenticatedServiceRequest,
  AuthenticatedUserRequest,
} from '../../libs/middlewares/types';
import { ValidationMiddleware } from '../../libs/middlewares/validation.middleware';
import { HttpMethod } from '../../libs/enums/http-methods.enum';
import { executeConnectorCommand } from '../tokens_manager/utils/connector.utils';
import { passes, refuseWhereNotOffered } from './feature';
import { ConnectorServiceResponse } from '../../libs/commands/connector_service/connector.service.command';

export const CREDENTIALS_PATH = '/:connectorId/ingest-admin/credentials';

const CONNECTOR_ID = /^[A-Za-z0-9_-]{1,128}$/;
/** A client younger than this may still be on its way to being bound. */
const UNBOUND_GRACE_MS = 10 * 60_000;
const SLUG_MAX = 48;
/** With every 503, as the push routes answer it. */
const RETRY_AFTER_SECONDS = '5';

interface Account {
  id: string;
  fullName: string;
}

interface Client {
  orgId: unknown;
  name?: string;
  tokenIdentityUserId?: unknown;
  createdAt?: Date | string;
}

export interface CredentialDeps {
  enabled: () => Promise<boolean>;
  authenticate: RequestHandler;
  /** Lets in only the connectors service's token for removing a source's access. */
  authenticateService: RequestHandler;
  removeAccount: (orgId: string, accountId: string) => Promise<void>;
  connectorUrl: () => string;
  /** The org's live service account of this name. */
  findAccount: (orgId: string, slug: string) => Promise<Account | null>;
  /** The id of the account made. */
  createAccount: (
    orgId: string,
    input: { slug: string; fullName: string },
  ) => Promise<string>;
  createClient: (params: {
    orgId: string;
    createdBy: string;
    serviceAccountId: string;
    name: string;
  }) => Promise<{ clientId: string; clientSecret: string }>;
  revokeClient: (params: {
    orgId: string;
    clientId: string;
    revokedBy: string | null;
  }) => Promise<void>;
  listClientIds: (
    orgId: string,
    options?: { removed?: boolean },
  ) => Promise<string[]>;
  findClient: (clientId: string) => Promise<Client | null>;
}

const sourceParams = z.object({
  params: z.object({
    connectorId: z.string().regex(CONNECTOR_ID),
    clientId: z.string().optional(),
  }),
});

const slugOf = (connectorId: string): string =>
  `push-${connectorId.toLowerCase().replace(/[^a-z0-9]+/g, '-')}`
    .slice(0, SLUG_MAX)
    .replace(/-+$/, '');

/** What marks the account and the clients of a source as made here. */
const accountName = (connectorId: string): string =>
  `Push to source ${connectorId}`;
const clientName = (connectorId: string): string =>
  `Push credential of ${connectorId}`;

interface Refusal {
  detail?: { reasonCode?: string; message?: string } | string;
}

const refusalOf = (response: ConnectorServiceResponse<unknown>): Error => {
  const detail = (response.data as Refusal | undefined)?.detail;
  // A 503 with a code: its text is written for the person who asked.
  if (
    response.statusCode === 503 &&
    typeof detail === 'object' &&
    detail.reasonCode !== undefined
  ) {
    return new ServiceUnavailableError(
      detail.message ?? 'The request could not be completed.',
      { reasonCode: detail.reasonCode, retryAfter: RETRY_AFTER_SECONDS },
    );
  }
  return handleBackendError(response, 'manage the credential of this source');
};

export function createCredentialRouter(deps: CredentialDeps): Router {
  const router = Router();

  const source = async <T>(
    req: Request,
    method: HttpMethod,
    clientId?: string,
  ): Promise<T> => {
    const { connectorId = '' } = req.params;
    const response = await executeConnectorCommand<T>(
      `${deps.connectorUrl()}/api/v1/connectors/${connectorId}/ingest-admin/credentials` +
        (clientId === undefined ? '' : `/${encodeURIComponent(clientId)}`),
      method,
      { authorization: String(req.headers.authorization) },
    );
    if (response.statusCode >= 300) {
      throw refusalOf(response);
    }
    return response.data as T;
  };

  const bound = async (req: Request): Promise<string[]> =>
    (await source<{ clientIds: string[] }>(req, HttpMethod.GET)).clientIds;

  const isOfSource = (
    client: Client | null,
    orgId: string,
    connectorId: string,
  ): client is Client =>
    client !== null &&
    String(client.orgId) === orgId &&
    client.name === clientName(connectorId);

  /** Every client made for the source, whichever account it acts as, a removed one included. */
  const clientsOf = async (
    orgId: string,
    connectorId: string,
    removed = false,
  ): Promise<Array<[string, Client]>> => {
    const found: Array<[string, Client]> = [];
    for (const clientId of await deps.listClientIds(orgId, { removed })) {
      const client = await deps.findClient(clientId);
      if (isOfSource(client, orgId, connectorId)) {
        found.push([clientId, client]);
      }
    }
    return found;
  };

  /**
   * Whether the account of the source's name is its own: made for it, or acted as by one of its clients, which only
   * these routes make, revoked ones included. The second holds after an admin renames the account.
   */
  const isOwnAccount = async (
    account: Account,
    orgId: string,
    connectorId: string,
  ): Promise<boolean> =>
    account.fullName === accountName(connectorId) ||
    (await clientsOf(orgId, connectorId, true)).some(
      ([, client]) => String(client.tokenIdentityUserId) === account.id,
    );

  const accountOf = async (
    connectorId: string,
    orgId: string,
  ): Promise<Account | null> => {
    const account = await deps.findAccount(orgId, slugOf(connectorId));
    return account && (await isOwnAccount(account, orgId, connectorId))
      ? account
      : null;
  };

  /** Makes the account if there is none; a name held by anything else is refused. */
  const ensureAccount = async (
    connectorId: string,
    orgId: string,
  ): Promise<string> => {
    const slug = slugOf(connectorId);
    const held = await deps.findAccount(orgId, slug);
    if (!held) {
      return deps.createAccount(orgId, {
        slug,
        fullName: accountName(connectorId),
      });
    }
    if (!(await isOwnAccount(held, orgId, connectorId))) {
      throw new ConflictError(`The name ${slug} is already in use.`);
    }
    return held.id;
  };

  /** Clients of the source that it does not accept: what a killed process leaves. */
  const revokeUnbound = async (
    orgId: string,
    connectorId: string,
    accepted: string[],
    revokedBy: string,
  ): Promise<void> => {
    for (const [clientId, client] of await clientsOf(orgId, connectorId)) {
      if (accepted.includes(clientId)) continue;
      if (
        Date.now() - new Date(client.createdAt ?? 0).getTime() >
        UNBOUND_GRACE_MS
      ) {
        await deps.revokeClient({ orgId, clientId, revokedBy });
      }
    }
  };

  /** The clients of a source that is being removed. Also covers one never bound. */
  const revokeAll = async (
    orgId: string,
    connectorId: string,
    revokedBy: string | null,
  ): Promise<void> => {
    for (const [clientId] of await clientsOf(orgId, connectorId)) {
      await deps.revokeClient({ orgId, clientId, revokedBy });
    }
  };

  const createdAt = async (clientId: string): Promise<string> =>
    new Date(
      (await deps.findClient(clientId))?.createdAt ?? Date.now(),
    ).toISOString();

  type Handler = (
    req: AuthenticatedUserRequest,
    res: Response,
    who: { orgId: string; userId: string; connectorId: string },
  ) => Promise<void>;

  const signedIn: RequestHandler = (
    req: AuthenticatedUserRequest,
    _res,
    next,
  ) => {
    if (req.user && req.user.isOAuth !== true) {
      next();
      return;
    }
    next(
      new ForbiddenError('Sign in to manage the credential of a source.', {
        reasonCode: 'wrong_credential',
      }),
    );
  };

  const whenOn: RequestHandler = (_req, _res, next) => {
    void passes(deps.enabled).then((on) => {
      next(
        on
          ? undefined
          : new NotFoundError('No such route.', { reasonCode: 'not_found' }),
      );
    }, next);
  };

  // With the feature off no credential is made; the ones there are can be listed and revoked. The flag is the
  // caller's workspace's, so it is asked once the caller is known.
  const route = (
    handler: Handler,
    { makes = false } = {},
  ): RequestHandler[] => [
    (req: Request, res: Response, next: NextFunction): void => {
      res.setHeader('Cache-Control', 'no-store');
      next(
        CONNECTOR_ID.test(req.params.connectorId ?? '')
          ? undefined
          : new NotFoundError('No such route.', { reasonCode: 'not_found' }),
      );
    },
    (req, res, next) => deps.authenticate(req, res, next),
    signedIn,
    ...(makes ? [whenOn, refuseWhereNotOffered] : []),
    // Takes no body; a `connectorId` of another shape never gets here.
    ValidationMiddleware.validate(sourceParams),
    (req: AuthenticatedUserRequest, res, next) => {
      handler(req, res, {
        // `signedIn` let only an authenticated request this far.
        orgId: String(currentOrgContext().orgId),
        userId: String(req.user?.userId),
        connectorId: String(req.params.connectorId),
      }).catch(next);
    },
  ];

  // The connectors service, once the graph delete of a source has committed; until then the credential stays, so a
  // delete that fails leaves a source that works. Repeatable. The org is the token's, never the request's.
  router.post(
    '/internal/custom-sources/:connectorId/remove-access',
    (req, res, next) => deps.authenticateService(req, res, next),
    // Takes no body. After the service token, so a caller without one learns nothing about the id.
    ValidationMiddleware.validate(sourceParams),
    (req: AuthenticatedServiceRequest, res: Response, next: NextFunction) => {
      const connectorId = String(req.params.connectorId);
      const orgId = String(req.tokenPayload?.orgId ?? '');
      if (orgId === '') {
        next(new BadRequestError('This is not a source to remove.'));
        return;
      }
      (async (): Promise<void> => {
        // Told before the clients go: they may be what shows that a renamed account is the source's.
        const account = await accountOf(connectorId, orgId);
        await revokeAll(orgId, connectorId, null);
        if (account) await deps.removeAccount(orgId, account.id);
        res.status(204).end();
      })().catch(next);
    },
  );

  router.get(
    CREDENTIALS_PATH,
    ...route(async (req, res, { orgId }) => {
      const credentials = [];
      for (const clientId of await bound(req)) {
        const client = await deps.findClient(clientId);
        if (!client || String(client.orgId) !== orgId) continue;
        credentials.push({
          clientId,
          createdAt: await createdAt(clientId),
          lastUsedAt: null,
        });
      }
      res.json({ credentials });
    }),
  );

  router.post(
    CREDENTIALS_PATH,
    ...route(
      async (req, res, { orgId, userId, connectorId }) => {
        // First, so nothing is made for a caller or a source it would not be bound to.
        const accepted = await bound(req);
        const accountId = await ensureAccount(connectorId, orgId);
        await revokeUnbound(orgId, connectorId, accepted, userId);
        const made = await deps.createClient({
          orgId,
          createdBy: userId,
          serviceAccountId: accountId,
          name: clientName(connectorId),
        });
        let replaced: string[];
        try {
          ({ replaced } = await source<{ replaced: string[] }>(
            req,
            HttpMethod.PUT,
            made.clientId,
          ));
        } catch (error) {
          await deps.revokeClient({
            orgId,
            clientId: made.clientId,
            revokedBy: userId,
          });
          throw error;
        }
        for (const clientId of replaced) {
          await deps.revokeClient({ orgId, clientId, revokedBy: userId });
        }
        res
          .status(201)
          .location(`${req.baseUrl}${req.path}/${made.clientId}`)
          .json({ ...made, createdAt: await createdAt(made.clientId) });
      },
      { makes: true },
    ),
  );

  router.delete(
    `${CREDENTIALS_PATH}/:clientId`,
    ...route(async (req, res, { orgId, userId, connectorId }) => {
      const clientId = String(req.params.clientId);
      await source(req, HttpMethod.DELETE, clientId);
      if (isOfSource(await deps.findClient(clientId), orgId, connectorId)) {
        await deps.revokeClient({ orgId, clientId, revokedBy: userId });
      }
      res.status(204).end();
    }),
  );

  return router;
}
