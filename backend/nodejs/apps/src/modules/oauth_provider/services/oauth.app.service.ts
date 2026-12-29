import { injectable, inject } from 'inversify';
import { randomUUID } from 'crypto';
import crypto from 'crypto';
import { generateClientSecret } from '../utils/client-secret';
import { Logger } from '../../../libs/services/logger.service';
import { EncryptionService } from '../../../libs/encryptor/encryptor';
import { ScopeValidatorService } from './scope.validator.service';
import { withoutRetiredScopes } from '../config/scopes.config';
import { OAuthTokenService } from './oauth_token.service';
import {
  getOAuthAppRepository,
  OAuthAppStatus,
  OAuthGrantType,
  type OAuthAppDto,
  type OAuthAppPatch,
  type UpdateOwnedOptions,
} from '../../../libs/repositories/oauth-app';
import { idOf, isValidId } from '../../../libs/repositories/ids';
import {
  isKnowledgeLimitWithin,
  readStoredKnowledgeLimit,
  sameKnowledgeLimit,
  toKnowledgeLimit,
} from '../types/knowledge_limit';
import {
  CLIENT_CREDENTIALS_GAIN_WITH_UNREADABLE_LIMIT_MESSAGE,
  clientCredentialsKnowledgeLimit,
} from './client-credentials-knowledge-limit';
import {
  InvalidClientError,
  InvalidRedirectUriError,
} from '../../../libs/errors/oauth.errors';
import {
  NotFoundError,
  BadRequestError,
  ForbiddenError,
  ConflictError,
} from '../../../libs/errors/http.errors';
import { ADMIN_ACCESS_REQUIRED_MESSAGE } from '../../user_management/services/user-admin.service';
import { getUserRepository } from '../../../libs/repositories/user';
import {
  CreateOAuthAppRequest,
  UpdateOAuthAppRequest,
  OAuthAppResponse,
  OAuthAppWithSecret,
  ListAppsQuery,
  PaginatedResponse,
} from '../types/oauth.types';
import {
  ALLOWED_CUSTOM_REDIRECT_URIS,
  FIRST_PARTY_DEVICE_CLIENT_ID,
  INGEST_APP_CLIENT_ID_PREFIX,
} from '../constants/constants';
import { CONNECTOR_INGEST_SCOPE } from '../../../libs/utils/ingest-scope';
import {
  OAUTH_APP_SECRET_REGENERATED,
  OAUTH_APP_SUSPENDED,
  notifyOwner,
} from '../../notification/registry/account-events';

// RFC 6749 §4.4: the client credentials grant MUST only be used by confidential clients.
const CLIENT_CREDENTIALS_PUBLIC_CLIENT_MESSAGE =
  'client_credentials is only allowed for confidential clients: a public client cannot keep a secret.';
// An app saved without the flag is confidential, the schema's default.
const isPublicClient = (app: { isConfidential?: boolean }): boolean =>
  app.isConfidential === false;

/** Token lifetimes, in seconds, of a dynamically registered client. */
export const DYNAMIC_ACCESS_TOKEN_LIFETIME = 3600;
export const DYNAMIC_REFRESH_TOKEN_LIFETIME = 2592000;

export const APP_WORKSPACE_MISMATCH_MESSAGE =
  'This application belongs to a different workspace. Switch to that workspace and try again.';

/** DCR apps and the first-party device app are registered once per instance, not by a workspace or a person. */
export function isInstanceApp(app: OAuthAppDto): boolean {
  return (
    app.isDynamic === true || app.clientId === FIRST_PARTY_DEVICE_CLIENT_ID
  );
}

/** An app issues tokens only for the workspace that created it; every workspace may use an instance app. */
export function isAppUsableInOrg(app: OAuthAppDto, orgId: string): boolean {
  return isInstanceApp(app) || app.orgId === orgId;
}

function requireActive(app: OAuthAppDto): OAuthAppDto {
  if (app.status !== OAuthAppStatus.ACTIVE) {
    throw new InvalidClientError(`OAuth app is ${app.status}`, {
      status: app.status,
    });
  }
  return app;
}

const LOOPBACK_HOSTS = new Set(['localhost', '127.0.0.1', '[::1]']);

/** Schemes that run script or read local files. Never honoured, even when already stored. */
const SCRIPT_CAPABLE_REDIRECT_SCHEMES = new Set([
  'javascript:',
  'data:',
  'file:',
  'vbscript:',
  'blob:',
  'about:',
  'filesystem:',
]);

/** Refused for new registrations: the script-capable schemes and network schemes that are never an app's callback. */
const BLOCKED_REDIRECT_SCHEMES = new Set([
  ...SCRIPT_CAPABLE_REDIRECT_SCHEMES,
  'ftp:',
  'ws:',
  'wss:',
]);

/** True for a script-capable scheme, and for a URI that does not parse: its scheme cannot be checked. */
function isScriptCapableRedirectUri(uri: string): boolean {
  try {
    return SCRIPT_CAPABLE_REDIRECT_SCHEMES.has(new URL(uri).protocol);
  } catch {
    return true;
  }
}

/**
 * Refuses an address no browser is sent to as written: a user name or password in it, a `*` (nothing is matched as a
 * wildcard), a space, a `#` even with nothing after it, or `https:host` without its slashes.
 */
function assertPlainRedirectUri(uri: string, parsed: URL): void {
  if (uri.includes('#')) {
    throw new InvalidRedirectUriError(
      `Redirect URI must not contain a fragment: ${uri}`,
    );
  }
  if (
    parsed.username !== '' ||
    parsed.password !== '' ||
    /[\s*]/.test(uri) ||
    /^https?:(?!\/\/)/i.test(uri)
  ) {
    throw new InvalidRedirectUriError(
      `Redirect URI must be a full address without a user name, a space or "*": ${uri}`,
    );
  }
}

/**
 * RFC 8252 §7.3: a native app listens on a port it picks at run time, so a loopback redirect URI
 * registered without a port matches the same URI on any port.
 */
export function loopbackMatchesAnyPort(
  registered: string,
  requested: string,
): boolean {
  let r: URL;
  let q: URL;
  try {
    r = new URL(registered);
    q = new URL(requested);
  } catch {
    return false;
  }
  return (
    r.protocol === 'http:' &&
    r.port === '' &&
    LOOPBACK_HOSTS.has(r.hostname) &&
    q.protocol === r.protocol &&
    q.hostname === r.hostname &&
    q.pathname === r.pathname &&
    q.search === r.search &&
    q.hash === '' &&
    !q.username &&
    !q.password
  );
}

/** What an unknown client_id is told. A client the caller's workspace cannot use is told the same. */
export const UNKNOWN_CLIENT_MESSAGE = 'Invalid client_id';

/** The signed-in person asking to authorize a client. */
export interface AuthorizeCaller {
  userId: string;
  orgId: string;
  email: string;
}

/**
 * Fields that let `caller` switch to the workspace that owns `app`, or null. Return
 * fields only to someone who belongs to that workspace: anyone else gets the
 * unknown-client answer, which says nothing about the client or who owns it.
 */
type WorkspaceMismatchDetails = (
  app: OAuthAppDto,
  caller: AuthorizeCaller,
) => Promise<Record<string, string> | null>;

let workspaceMismatchDetails: WorkspaceMismatchDetails = () =>
  Promise.resolve(null);

/** Lets a build name the owning workspace to a caller who may switch to it; none by default. */
export function setWorkspaceMismatchDetails(
  fn: WorkspaceMismatchDetails,
): void {
  workspaceMismatchDetails = fn;
}

export function getWorkspaceMismatchDetails(
  app: OAuthAppDto,
  caller: AuthorizeCaller,
): Promise<Record<string, string> | null> {
  return workspaceMismatchDetails(app, caller);
}

/** Its `client_credentials` tokens act as a service account, so who holds its secret holds that account. */
const actsAsServiceAccount = (app: OAuthAppDto): boolean =>
  Boolean(app.tokenIdentityUserId) &&
  app.allowedGrantTypes.includes(OAuthGrantType.CLIENT_CREDENTIALS);

const addsTo = (next: string[] | undefined, current: string[]): boolean =>
  next?.some((v) => !current.includes(v)) === true;

@injectable()
export class OAuthAppService {
  constructor(
    @inject('Logger') private logger: Logger,
    @inject('EncryptionService') private encryptionService: EncryptionService,
    @inject('ScopeValidatorService')
    private scopeValidatorService: ScopeValidatorService,
    @inject('OAuthTokenService')
    private oauthTokenService: OAuthTokenService,
  ) {}

  /**
   * Create a new OAuth app
   */
  async createApp(
    orgId: string,
    createdBy: string,
    isAdmin: boolean,
    data: CreateOAuthAppRequest,
  ): Promise<OAuthAppWithSecret> {
    // Validate scopes
    this.scopeValidatorService.validateRequestedScopes(
      data.allowedScopes,
      this.scopeValidatorService.getAllowedScopeNamesForRole(isAdmin),
    );

    // Validate grant types
    const allowedGrantTypes = data.allowedGrantTypes || [
      OAuthGrantType.AUTHORIZATION_CODE,
      OAuthGrantType.REFRESH_TOKEN,
    ];
    this.validateGrantTypes(allowedGrantTypes);
    if (
      isPublicClient(data) &&
      allowedGrantTypes.includes(OAuthGrantType.CLIENT_CREDENTIALS)
    ) {
      throw new BadRequestError(CLIENT_CREDENTIALS_PUBLIC_CLIENT_MESSAGE);
    }

    // An app that allows client_credentials gets tokens with no person in
    // them. Without a service account to act as, it falls back to whoever
    // created it (`oauth.provider.controller.ts`, where the identity resolves
    // to `tokenIdentityUserId ?? createdBy`) — so an app created by an
    // administrator would carry administrator rights for as long as it lives,
    // with nothing on screen saying so.
    //
    // Required at creation rather than offered, because a safety step nobody
    // is asked about is one almost nobody takes. Only this grant needs it:
    // an authorization_code app acts as the person who authorised it.
    const needsServiceAccount = allowedGrantTypes.includes(
      OAuthGrantType.CLIENT_CREDENTIALS,
    );
    let tokenIdentityUserId: string | undefined;
    if (needsServiceAccount) {
      // Choosing the service account decides whose documents this app's
      // tokens reach, so it is an administrator's decision wherever it is
      // made. Changing it later already requires one (`userAdminCheck` on
      // PUT /oauth-clients/:appId/token-identity); creating an app does not,
      // because any member may create an authorization_code app. Without this
      // a member could set at creation what they would be refused a minute
      // later — and knowing one service account id is enough, since the
      // lookup only checks the org, the kind and that it is enabled.
      if (!isAdmin) {
        throw new ForbiddenError(ADMIN_ACCESS_REQUIRED_MESSAGE);
      }
      if (!data.tokenIdentityUserId) {
        throw new BadRequestError(
          'An application that uses client_credentials must name the service ' +
            'account its tokens act as. Without one it would act as whoever ' +
            'created it.',
        );
      }
      tokenIdentityUserId = await this.requireUsableServiceAccount(
        data.tokenIdentityUserId,
        orgId,
      );
      await clientCredentialsKnowledgeLimit().checkSave(
        toKnowledgeLimit(data.knowledgeLimit),
        undefined,
        false,
        { orgId, identityUserId: tokenIdentityUserId, identityChanged: true },
      );
    }

    const redirectUris = data.redirectUris || [];
    this.validateRedirectUris(redirectUris);

    // Generate credentials
    const clientId = randomUUID();
    const clientSecret = generateClientSecret();
    const clientSecretEncrypted = this.encryptionService.encrypt(clientSecret);

    const app = await getOAuthAppRepository().create({
      clientId,
      clientSecretEncrypted,
      name: data.name,
      description: data.description,
      orgId,
      createdBy,
      tokenIdentityUserId,
      redirectUris,
      allowedGrantTypes,
      allowedScopes: data.allowedScopes,
      homepageUrl: data.homepageUrl,
      privacyPolicyUrl: data.privacyPolicyUrl,
      termsOfServiceUrl: data.termsOfServiceUrl,
      isConfidential: data.isConfidential ?? true,
      accessTokenLifetime: data.accessTokenLifetime ?? 3600,
      refreshTokenLifetime: data.refreshTokenLifetime ?? 2592000,
      knowledgeLimit: data.knowledgeLimit,
    });

    this.logger.info('OAuth app created', {
      app_id: app._id,
      client_id: clientId,
      org_id: orgId,
      name: data.name,
    });

    return {
      ...this.toAppResponse(app),
      clientSecret,
    };
  }

  /**
   * The only way a client comes to hold `connector:ingest`. Its tokens act as
   * `serviceAccountId`; no app route lists or changes it. The secret is not
   * readable again. The caller has checked that the actor is an admin.
   */
  async createIngestClient(params: {
    orgId: string;
    createdBy: string;
    serviceAccountId: string;
    name: string;
  }): Promise<{ clientId: string; clientSecret: string }> {
    const tokenIdentityUserId = await this.requireUsableServiceAccount(
      params.serviceAccountId,
      params.orgId,
    );
    const clientId = `${INGEST_APP_CLIENT_ID_PREFIX}${randomUUID()}`;
    const clientSecret = this.generateClientSecret();
    await getOAuthAppRepository().create({
      clientId,
      clientSecretEncrypted: this.encryptionService.encrypt(clientSecret),
      name: params.name,
      orgId: params.orgId,
      createdBy: params.createdBy,
      tokenIdentityUserId,
      redirectUris: [],
      allowedGrantTypes: [OAuthGrantType.CLIENT_CREDENTIALS],
      allowedScopes: [CONNECTOR_INGEST_SCOPE],
      isConfidential: true,
      accessTokenLifetime: 3600,
    });
    this.logger.info('Push client created', {
      client_id: clientId,
      org_id: params.orgId,
      user_id: params.createdBy,
    });
    return { clientId, clientSecret };
  }

  /** Ends a push client and every token it holds. Safe to call again after a failure. */
  async revokeIngestClient(params: {
    orgId: string;
    clientId: string;
    revokedBy: string | null;
  }): Promise<void> {
    const { orgId, clientId } = params;
    const app = await getOAuthAppRepository().findByClientId(clientId);
    if (
      !app ||
      app.orgId !== orgId ||
      !clientId.startsWith(INGEST_APP_CLIENT_ID_PREFIX)
    ) {
      throw new NotFoundError('OAuth app not found');
    }
    // Deleted first, so nothing new is minted while the tokens go.
    await getOAuthAppRepository().softDeleteIngestClient(
      orgId,
      clientId,
      params.revokedBy,
    );
    await this.oauthTokenService.revokeAllTokensForApp(clientId);
    this.logger.info('Push client revoked', {
      client_id: clientId,
      org_id: orgId,
      user_id: params.revokedBy,
    });
  }

  /**
   * The service account an app's own tokens may act as, or a refusal.
   *
   * `kind` is part of the query on purpose: a colleague's user id cannot be
   * used here to make an app's tokens act as them. Shared by creation and
   * re-binding so the two cannot drift on what counts as a valid target.
   */
  private async requireUsableServiceAccount(
    serviceAccountId: string,
    orgId: string,
  ): Promise<string> {
    if (!isValidId(serviceAccountId)) {
      throw new NotFoundError(
        'That service account was not found in this organisation. Choose one ' +
          'from Workspace → Service accounts, or create one there first.',
      );
    }

    const serviceAccount = await getUserRepository().getLiveFields(
      orgId,
      serviceAccountId,
      ['isDisabled'],
      { serviceOnly: true },
    );

    if (!serviceAccount) {
      throw new NotFoundError(
        'That service account was not found in this organisation. Choose one ' +
          'from Workspace → Service accounts, or create one there first.',
      );
    }
    if (serviceAccount.isDisabled === true) {
      throw new BadRequestError(
        'That service account is disabled. Enable it before pointing an application at it.',
      );
    }

    return serviceAccountId;
  }

  /**
   * Point an app's `client_credentials` tokens at a different service account.
   *
   * This is the way out of the problem the grant has: without it, a token
   * minted from an app acts as whoever created that app, carrying their
   * document access and their role, and stops working when they leave. Aimed
   * at a service account instead, it acts as an identity that exists for the
   * job, holds only what someone granted it, and survives any one person
   * leaving.
   *
   * Clearing it (`serviceAccountId: null`) is refused while the app allows
   * the grant, since that would put the tokens back on the creator — the
   * thing this exists to prevent. Only an app that does not allow the grant
   * can be cleared. An app that predates the requirement and still allows it
   * is refused too, even though it has no binding to remove — the carve-out
   * for those lives on `updateApp`, which lets them be edited, and not here.
   *
   * Revokes the tokens the app has already issued. They are not carried over
   * to the new identity: the middleware reads this field per request, and a
   * token whose `createdBy` claim disagrees with the record is refused with
   * 401 rather than honoured as the new account. So a token minted before
   * the change stops working, which is the point — anything still holding
   * one has to ask for another.
   *
   * The app's `createdBy` is untouched: that is who manages the app, and it
   * is what Developer Settings filters on. Moving it would leave the app
   * visible to nobody, since no person can sign in as a service account.
   */
  async setTokenIdentity(
    appId: string,
    orgId: string,
    userId: string,
    serviceAccountId: string | null,
    isAdmin = false,
  ): Promise<OAuthAppResponse> {
    if (!isValidId(appId)) {
      throw new NotFoundError('OAuth app not found');
    }
    const repo = getOAuthAppRepository();
    // An administrator chooses an account for anyone's app. Putting an app back on
    // its creator (null) stays with the creator.
    const app = await this.findManageable(
      orgId,
      userId,
      isAdmin && serviceAccountId !== null,
      appId,
    );
    if (!app) {
      throw new NotFoundError('OAuth app not found');
    }

    // Captured before anything is changed, so a failed revocation can put it
    // back rather than restoring the value it was just set to.
    const previousIdentity = app.tokenIdentityUserId;

    if (serviceAccountId === null) {
      // Clearing it puts the tokens back on the app's creator, which is the
      // thing creation and the update path both exist to prevent. Refused
      // while the grant is allowed, so a binding this product now requires is
      // not one request away from being undone.
      //
      // Switching to a different service account stays allowed, and an app
      // that is already unbound never needs this call, so nothing legacy is
      // frozen by it.
      if (app.allowedGrantTypes.includes(OAuthGrantType.CLIENT_CREDENTIALS)) {
        throw new BadRequestError(
          'This application uses client_credentials, so it must act as a ' +
            'service account. Point it at a different one instead of ' +
            'clearing it; clearing it would put its tokens back on whoever ' +
            'created the application.',
        );
      }
    }
    const newIdentity =
      serviceAccountId === null
        ? undefined
        : await this.requireUsableServiceAccount(serviceAccountId, orgId);

    // A limit the application keeps is now judged for the account it moves to.
    if (
      newIdentity !== undefined &&
      app.allowedGrantTypes.includes(OAuthGrantType.CLIENT_CREDENTIALS)
    ) {
      const kept = toKnowledgeLimit(app.knowledgeLimit);
      await clientCredentialsKnowledgeLimit().checkSave(kept, kept, true, {
        orgId,
        identityUserId: newIdentity,
        identityChanged:
          previousIdentity === undefined ||
          idOf(previousIdentity) !== newIdentity,
      });
    }

    // Writes name the app's creator as its owner; the caller may be an administrator.
    // Saved only beside the grant it was judged with: the creator may be
    // editing the grants meanwhile. And only over the account read above: a
    // rollback puts that one back, so a change saved in between would be lost.
    const hadClientCredentials = app.allowedGrantTypes.includes(
      OAuthGrantType.CLIENT_CREDENTIALS,
    );
    const updated = await repo.updateOwned(
      orgId,
      idOf(app.createdBy),
      appId,
      { tokenIdentityUserId: newIdentity },
      {
        overClientCredentials: hadClientCredentials,
        overTokenIdentityUserId: previousIdentity ?? null,
      },
    );
    if (!updated) {
      throw new NotFoundError('OAuth app not found');
    }

    // Every token this app has already issued was minted carrying the old
    // identity, and that claim is what the Python services read to decide
    // whose documents a request may reach. Leaving them alive would mean the
    // application went on acting as the previous identity until they expired
    // — the very situation an administrator makes this change to end.
    //
    // It is also the honest reading of what just happened: the application is
    // no longer the same principal, so its credentials should not be either.
    // Whatever uses it needs a new token.
    try {
      await this.oauthTokenService.revokeAllTokensForApp(updated.clientId);
    } catch (error) {
      // The new identity is already committed, and every outstanding token
      // still carries the old one. Putting the identity back leaves the
      // application as it was rather than half-changed, and the caller is
      // told the change did not happen.
      //
      // Only while the app still acts as what this request saved: a choice
      // made since stands. And an app that had no account and no
      // client_credentials is not left without an account once an edit has
      // given it that grant, or its tokens would act as its creator. The
      // owner is read again: the app may have passed to somebody else, and
      // tokens of an app that had the grant but no account must not come to
      // act as them.
      const current = await repo.findInOrg(orgId, appId);
      const wouldActAsNewOwner =
        !previousIdentity &&
        hadClientCredentials &&
        idOf(current?.createdBy) !== idOf(app.createdBy);
      if (current && !wouldActAsNewOwner) {
        await repo.updateOwned(
          orgId,
          idOf(current.createdBy),
          appId,
          { tokenIdentityUserId: previousIdentity },
          {
            overTokenIdentityUserId: newIdentity ?? null,
            ...(!previousIdentity && !hadClientCredentials
              ? { overClientCredentials: false }
              : {}),
            ignoreStale: true,
          },
        );
      }
      throw error;
    }

    this.logger.info('OAuth app token identity changed', {
      app_id: appId,
      org_id: orgId,
      user_id: userId,
      service_account_id: serviceAccountId,
    });
    return this.toAppResponse(updated);
  }

  /**
   * RFC 7591 Dynamic Client Registration.
   * Never accepts `client_credentials`. The grant carries no identity of
   * its own, so AuthMiddleware resolves its tokens to the app's
   * `createdBy` — they act as the person who registered the client, with
   * that person's documents and role. That is not an identity a client
   * registered dynamically, without review, should be able to obtain.
   */
  async createDynamicClient(params: {
    /** A client metadata document URL; a random id otherwise. */
    clientId?: string;
    orgId: string;
    createdBy: string;
    name: string;
    redirectUris: string[];
    allowedGrantTypes: OAuthGrantType[];
    allowedScopes: string[];
    isConfidential: boolean;
    homepageUrl?: string;
    privacyPolicyUrl?: string;
    termsOfServiceUrl?: string;
    logoUrl?: string;
  }): Promise<OAuthAppWithSecret> {
    if (params.allowedGrantTypes.includes(OAuthGrantType.CLIENT_CREDENTIALS)) {
      throw new BadRequestError(
        'client_credentials is not allowed for dynamically registered clients',
      );
    }
    this.validateGrantTypes(params.allowedGrantTypes);
    this.validateDcrRedirectUris(params.redirectUris);

    const clientId = params.clientId ?? randomUUID();
    const clientSecret = generateClientSecret();
    const clientSecretEncrypted = this.encryptionService.encrypt(clientSecret);

    const app = await getOAuthAppRepository().create({
      clientId,
      clientSecretEncrypted,
      name: params.name,
      orgId: params.orgId,
      createdBy: params.createdBy,
      redirectUris: params.redirectUris,
      allowedGrantTypes: params.allowedGrantTypes,
      allowedScopes: params.allowedScopes,
      homepageUrl: params.homepageUrl,
      privacyPolicyUrl: params.privacyPolicyUrl,
      termsOfServiceUrl: params.termsOfServiceUrl,
      logoUrl: params.logoUrl,
      isConfidential: params.isConfidential,
      isDynamic: true,
      accessTokenLifetime: DYNAMIC_ACCESS_TOKEN_LIFETIME,
      refreshTokenLifetime: DYNAMIC_REFRESH_TOKEN_LIFETIME,
    });

    this.logger.info('Dynamically registered OAuth client', {
      client_id: clientId,
      org_id: params.orgId,
      is_confidential: params.isConfidential,
    });

    return {
      ...this.toAppResponse(app),
      clientSecret,
    };
  }

  /**
   * Get OAuth app by ID
   */
  async getAppById(
    appId: string,
    orgId: string,
    userId: string,
    isAdmin = false,
  ): Promise<OAuthAppResponse> {
    const app = await this.findManageable(orgId, userId, isAdmin, appId);

    if (!app) {
      throw new NotFoundError('OAuth app not found');
    }

    return this.toAppResponse(app);
  }

  /**
   * Get OAuth app by client ID
   */
  async getAppByClientId(clientId: string): Promise<OAuthAppDto> {
    const app = await getOAuthAppRepository().findLiveByClientId(clientId);

    if (!app) {
      throw new InvalidClientError(UNKNOWN_CLIENT_MESSAGE);
    }

    return requireActive(app);
  }

  /**
   * The client a person of `orgId` may authorize. A client their workspace cannot use
   * is refused as an unknown client_id before its status or redirect URIs are read,
   * so the answer does not tell them it exists.
   */
  async getAppForOrg(clientId: string, orgId: string): Promise<OAuthAppDto> {
    const app = await getOAuthAppRepository().findLiveByClientId(clientId);

    if (!app || !orgId || !isAppUsableInOrg(app, orgId)) {
      throw new InvalidClientError(UNKNOWN_CLIENT_MESSAGE);
    }

    return requireActive(app);
  }

  /**
   * For a client the caller's workspace cannot use: the fields the build adds so the
   * caller can switch to the owning workspace, or null. A failure answers null, so
   * the caller still gets the unknown-client answer.
   */
  async workspaceSwitchDetails(
    clientId: string,
    caller: AuthorizeCaller,
  ): Promise<Record<string, string> | null> {
    try {
      const app = await getOAuthAppRepository().findLiveByClientId(clientId);
      if (
        !app ||
        app.status !== OAuthAppStatus.ACTIVE ||
        !caller.orgId ||
        isAppUsableInOrg(app, caller.orgId)
      ) {
        return null;
      }
      return await getWorkspaceMismatchDetails(app, caller);
    } catch (error) {
      this.logger.warn('oauth.workspace_switch_lookup_failed', {
        error_class: error instanceof Error ? error.name : typeof error,
      });
      return null;
    }
  }

  /**
   * The caller's own apps, or for an administrator every app of the org, each
   * with who created it. `createdBy` narrows either to one person's.
   */
  async listApps(
    orgId: string,
    userId: string,
    query: ListAppsQuery,
    isAdmin = false,
  ): Promise<PaginatedResponse<OAuthAppResponse>> {
    const page = query.page || 1;
    const limit = query.limit || 20;
    const skip = (page - 1) * limit;
    const filter = { status: query.status, search: query.search, skip, limit };

    const repo = getOAuthAppRepository();
    const { rows: apps, total } = isAdmin
      ? await repo.listInOrg(orgId, { ...filter, createdBy: query.createdBy })
      : query.createdBy !== undefined && query.createdBy !== userId
        ? { rows: [], total: 0 }
        : await repo.listOwned(orgId, userId, filter);

    const creators = new Map<string, { fullName?: string; email?: string }>();
    if (isAdmin && apps.length > 0) {
      const ids = [...new Set(apps.map((app) => idOf(app.createdBy)))];
      for (const u of await getUserRepository().listNamesByIds(orgId, ids)) {
        creators.set(idOf(u._id), u);
      }
    }

    return {
      data: apps.map((app) => {
        const creator = creators.get(idOf(app.createdBy));
        return {
          ...this.toAppResponse(app),
          ...(creator?.fullName && { createdByName: creator.fullName }),
          ...(creator?.email && { createdByEmail: creator.email }),
        };
      }),
      pagination: {
        page,
        limit,
        total,
        totalPages: Math.ceil(total / limit),
      },
    };
  }

  /**
   * Update OAuth app
   */
  async updateApp(
    appId: string,
    orgId: string,
    userId: string,
    isAdmin: boolean,
    data: UpdateOAuthAppRequest,
  ): Promise<OAuthAppResponse> {
    const repo = getOAuthAppRepository();
    const app = await repo.findOwned(orgId, userId, appId);

    if (!app) {
      throw new NotFoundError('OAuth app not found');
    }

    // An app saved before config:write was retired may send it back; it is dropped
    // rather than refused, so the app can still be edited.
    if (data.allowedScopes) {
      data = {
        ...data,
        allowedScopes: withoutRetiredScopes(data.allowedScopes),
      };
    }

    // Validate scopes if provided
    if (data.allowedScopes) {
      this.scopeValidatorService.validateRequestedScopes(
        data.allowedScopes,
        this.scopeValidatorService.getAllowedScopeNamesForRole(isAdmin),
      );
    }

    // Validate redirect URIs if provided
    if (data.redirectUris) {
      this.validateRedirectUris(data.redirectUris, app.redirectUris);
    }

    // Validate grant types if provided
    if (data.allowedGrantTypes) {
      this.validateGrantTypes(data.allowedGrantTypes);

      // Creation requires a service account for client_credentials. Without
      // this, that requirement is one edit away from meaningless: make an
      // authorization_code app, then add the grant here and it falls back to
      // its creator again.
      //
      // Scoped to apps that are *gaining* the grant. An app that already has
      // it without a service account predates this rule, and refusing here
      // would mean it could not be renamed until it was migrated, which
      // punishes the wrong thing.
      const gainingClientCredentials =
        data.allowedGrantTypes.includes(OAuthGrantType.CLIENT_CREDENTIALS) &&
        !app.allowedGrantTypes.includes(OAuthGrantType.CLIENT_CREDENTIALS);

      // An instance app is no person's and acts as nobody: whoever edits it
      // and whatever it is bound to, it never gets client_credentials. The
      // owned lookup already leaves instance apps out; this keeps the rule here.
      if (
        data.allowedGrantTypes.includes(OAuthGrantType.CLIENT_CREDENTIALS) &&
        isInstanceApp(app)
      ) {
        throw new BadRequestError(
          'A dynamically registered client or the device login app cannot use client_credentials.',
        );
      }

      // Gaining the grant is the same decision as making it at creation, and
      // this route has no admin check of its own, so without this the gate on
      // creation is bypassed by making an authorization_code app and editing
      // it afterwards.
      if (gainingClientCredentials && !isAdmin) {
        throw new ForbiddenError(ADMIN_ACCESS_REQUIRED_MESSAGE);
      }

      // A public app that already has the grant predates this rule and keeps it, like an unbound one above.
      if (gainingClientCredentials && isPublicClient(app)) {
        throw new BadRequestError(CLIENT_CREDENTIALS_PUBLIC_CLIENT_MESSAGE);
      }

      if (gainingClientCredentials && !app.tokenIdentityUserId) {
        throw new BadRequestError(
          'Point this application at a service account before allowing ' +
            'client_credentials. Without one its tokens would act as whoever ' +
            'created it.',
        );
      }

      // And that the account still works. One bound months ago may since have
      // been disabled or deleted, in which case the update would succeed and
      // every token request afterwards would fail — a confusing way to find
      // out, and the check is the same one creation uses.
      if (gainingClientCredentials && app.tokenIdentityUserId) {
        await this.requireUsableServiceAccount(app.tokenIdentityUserId, orgId);
      }
    }

    const previousScopes = [...app.allowedScopes];
    const previousGrantTypes = [...app.allowedGrantTypes];
    const previousStoredLimit = app.knowledgeLimit;
    // Nothing validated the stored limit. One that cannot be read (a list
    // missing, not ids, or naming nothing) is compared with nothing: the
    // tokens issued under it may carry anything, so replacing or removing it
    // revokes them all below.
    const storedLimit = readStoredKnowledgeLimit(app.knowledgeLimit);
    const previousUnreadable = storedLimit === 'unreadable';
    const previousLimit = previousUnreadable ? undefined : storedLimit;

    // Update fields
    const patch: OAuthAppPatch = {};
    if (data.name !== undefined) patch.name = data.name;
    if (data.description !== undefined) patch.description = data.description;
    if (data.redirectUris !== undefined) patch.redirectUris = data.redirectUris;
    if (data.allowedGrantTypes !== undefined) {
      patch.allowedGrantTypes = data.allowedGrantTypes;
    }
    if (data.allowedScopes !== undefined) {
      patch.allowedScopes = data.allowedScopes;
    } else if (
      withoutRetiredScopes(app.allowedScopes).length !==
      app.allowedScopes.length
    ) {
      const kept = withoutRetiredScopes(app.allowedScopes);
      if (kept.length > 0) patch.allowedScopes = kept;
    }
    if (data.homepageUrl !== undefined) {
      patch.homepageUrl = data.homepageUrl ?? undefined;
    }
    if (data.privacyPolicyUrl !== undefined) {
      patch.privacyPolicyUrl = data.privacyPolicyUrl ?? undefined;
    }
    if (data.termsOfServiceUrl !== undefined) {
      patch.termsOfServiceUrl = data.termsOfServiceUrl ?? undefined;
    }
    if (data.accessTokenLifetime !== undefined) {
      patch.accessTokenLifetime = data.accessTokenLifetime;
    }
    if (data.refreshTokenLifetime !== undefined) {
      patch.refreshTokenLifetime = data.refreshTokenLifetime;
    }
    if (data.knowledgeLimit !== undefined) {
      patch.knowledgeLimit = data.knowledgeLimit ?? undefined;
    }

    // The knowledge limit rides in each token's claim. A narrowed one may
    // hide what a token reaches, so those tokens go below. A widened one
    // keeps them: each token, and each refresh, stays at the limit its user
    // agreed to, and the new items reach a user once they connect again.
    const newLimit =
      data.knowledgeLimit !== undefined
        ? toKnowledgeLimit(data.knowledgeLimit)
        : previousLimit;
    const hadClientCredentials = app.allowedGrantTypes.includes(
      OAuthGrantType.CLIENT_CREDENTIALS,
    );
    const hasClientCredentials = (
      data.allowedGrantTypes ?? app.allowedGrantTypes
    ).includes(OAuthGrantType.CLIENT_CREDENTIALS);
    const keepsUnreadableLimit =
      previousUnreadable && data.knowledgeLimit === undefined;
    if (keepsUnreadableLimit && hasClientCredentials && !hadClientCredentials) {
      throw new BadRequestError(
        CLIENT_CREDENTIALS_GAIN_WITH_UNREADABLE_LIMIT_MESSAGE,
      );
    }
    if (hasClientCredentials && !keepsUnreadableLimit) {
      await clientCredentialsKnowledgeLimit().checkSave(
        newLimit,
        previousLimit,
        hadClientCredentials,
        {
          orgId,
          identityUserId: idOf(app.tokenIdentityUserId ?? app.createdBy),
          identityChanged: false,
        },
      );
    }

    const limitNarrowed = previousUnreadable
      ? data.knowledgeLimit !== undefined
      : !isKnowledgeLimitWithin(previousLimit, newLimit);
    const limitWidened =
      !previousUnreadable &&
      !limitNarrowed &&
      !sameKnowledgeLimit(newLimit, previousLimit);
    // On an app acting as a service account, only an administrator adds reach:
    // a scope, grant type, redirect URI or a wider knowledge limit (an
    // unreadable limit replaced may be one). Anyone who manages the app may
    // still rename, describe and narrow it.
    const widens =
      addsTo(data.allowedScopes, app.allowedScopes) ||
      addsTo(data.allowedGrantTypes, app.allowedGrantTypes) ||
      addsTo(data.redirectUris, app.redirectUris) ||
      limitWidened ||
      (previousUnreadable && data.knowledgeLimit !== undefined);
    if (!isAdmin && widens && actsAsServiceAccount(app)) {
      throw new ForbiddenError(ADMIN_ACCESS_REQUIRED_MESSAGE);
    }
    if (limitWidened) {
      // Refresh tokens stored before they kept the user's limit take the
      // app's on refresh. Revoked before the save, so a refresh that still
      // gets through read the app before it and carries the old limit;
      // revoked after, a refresh in between could mint with the wider one.
      await this.oauthTokenService.revokeRefreshTokensWithoutKnowledgeLimit(
        app.clientId,
      );
    }

    // Saved only over the limit and the grant read above. Two edits from one
    // snapshot are each judged against it, so without this the later save
    // could pass as a widening while dropping what the earlier one added, or
    // one edit could add client_credentials while the other adds a limit. The
    // limit is matched as stored, not as read for judging, which fills in a
    // missing list.
    // A member's change is also pinned to the binding it was judged with, and
    // on a service account's app to the lists, so that an edit cannot put back
    // what an administrator removed meanwhile.
    const pinsBinding = !isAdmin && widens;
    const pinsLists = !isAdmin && actsAsServiceAccount(app);
    const judged =
      data.knowledgeLimit !== undefined ||
      data.allowedGrantTypes !== undefined ||
      pinsBinding ||
      (pinsLists && data.allowedScopes !== undefined);
    const updated = await repo.updateOwned(
      orgId,
      userId,
      appId,
      patch,
      judged
        ? {
            overKnowledgeLimit: previousStoredLimit ?? null,
            overClientCredentials: hadClientCredentials,
            // The grant is gained on the strength of this account.
            ...(pinsBinding || (hasClientCredentials && !hadClientCredentials)
              ? {
                  overTokenIdentityUserId: app.tokenIdentityUserId
                    ? idOf(app.tokenIdentityUserId)
                    : null,
                }
              : {}),
            ...(pinsLists && {
              overAllowedScopes: app.allowedScopes,
              overAllowedGrantTypes: app.allowedGrantTypes,
            }),
          }
        : undefined,
    );
    if (!updated) {
      throw new NotFoundError('OAuth app not found');
    }

    // Tokens carry their scopes in the claim, and neither Node nor the Python
    // services compare that claim with the app on each request. Removing a
    // scope therefore only takes effect for tokens issued after the change.
    // Dropping a retired scope does not revoke tokens: they lose it when used.
    const removedScopes = withoutRetiredScopes(previousScopes).filter(
      (scope) => !updated.allowedScopes.includes(scope),
    );
    if (removedScopes.length > 0 || limitNarrowed) {
      try {
        await this.oauthTokenService.revokeAllTokensForApp(updated.clientId);
      } catch (error) {
        // Put back only what this request changed, each field only while it
        // still holds what this request saved: an edit that landed since
        // stands, and was judged against what is stored.
        if (patch.allowedScopes !== undefined) {
          await repo.updateOwned(
            orgId,
            userId,
            appId,
            { allowedScopes: previousScopes },
            { overAllowedScopes: updated.allowedScopes, ignoreStale: true },
          );
        }
        const restoreGrants = async (): Promise<void> => {
          if (hasClientCredentials === hadClientCredentials) return;
          // Giving client_credentials back is gaining it again, so it waits
          // for the binding and the limit it was judged with: an edit since
          // may have unbound the app or set a limit that only an app without
          // the grant may keep.
          const regains = hadClientCredentials
            ? {
                overTokenIdentityUserId: app.tokenIdentityUserId ?? null,
                overKnowledgeLimit: previousStoredLimit ?? null,
              }
            : {};
          await repo.updateOwned(
            orgId,
            userId,
            appId,
            { allowedGrantTypes: previousGrantTypes },
            {
              overAllowedGrantTypes: updated.allowedGrantTypes,
              ...regains,
              ignoreStale: true,
            },
          );
        };
        // The old limit returns only beside the grant it was judged with: an
        // app that gained client_credentials since keeps the limit it gained
        // it with.
        const restoreLimit = async (): Promise<void> => {
          if (data.knowledgeLimit === undefined) return;
          await repo.updateOwned(
            orgId,
            userId,
            appId,
            { knowledgeLimit: previousStoredLimit },
            {
              overKnowledgeLimit: updated.knowledgeLimit ?? null,
              overClientCredentials:
                hadClientCredentials && hasClientCredentials,
              ignoreStale: true,
            },
          );
        };
        // Whichever order never leaves client_credentials beside a limit it
        // was not judged with: the grant is removed before the old limit
        // returns, and given back only after it has.
        if (hadClientCredentials) {
          await restoreLimit();
          await restoreGrants();
        } else {
          await restoreGrants();
          await restoreLimit();
        }
        throw error;
      }
      this.logger.info('OAuth app access changed; tokens revoked', {
        app_id: updated._id,
        org_id: orgId,
        removed_scopes: removedScopes,
        limit_narrowed: limitNarrowed,
      });
    }

    this.logger.info('OAuth app updated', {
      app_id: updated._id,
      org_id: orgId,
    });

    return this.toAppResponse(updated);
  }

  /**
   * Delete OAuth app (soft delete)
   */
  async deleteApp(
    appId: string,
    orgId: string,
    userId: string,
    isAdmin = false,
  ): Promise<void> {
    const repo = getOAuthAppRepository();
    const found = await this.findManageable(orgId, userId, isAdmin, appId);
    if (!found) {
      throw new NotFoundError('OAuth app not found');
    }
    // Deleted only once its tokens are gone: a deleted app cannot be found again to retry.
    await this.setStatusAndRevokeTokens(orgId, found, OAuthAppStatus.REVOKED);
    // A deleted app authenticates nobody, so its secret is not kept until the purge.
    const app = await repo.updateOwned(orgId, found.createdBy, appId, {
      isDeleted: true,
      deletedBy: userId,
      deletedAt: Date.now(),
      clientSecretEncrypted: '',
    });
    if (!app) {
      throw new NotFoundError('OAuth app not found');
    }

    this.logger.info('OAuth app deleted', {
      app_id: app._id,
      org_id: orgId,
      user_id: userId,
    });
  }

  /**
   * Regenerate client secret. On an app acting as a service account the new
   * secret is that account's credential, so only an administrator may.
   */
  async regenerateSecret(
    appId: string,
    orgId: string,
    userId: string,
    isAdmin = false,
  ): Promise<OAuthAppWithSecret> {
    const repo = getOAuthAppRepository();
    const current = await repo.findOwned(orgId, userId, appId);
    if (!current) {
      throw new NotFoundError('OAuth app not found');
    }
    // Written only over the secret read here: a rotation that lands meanwhile (removing or deactivating the creator
    // replaces the secret of their client_credentials apps) is not overwritten by one this call would hand back.
    let asJudged: UpdateOwnedOptions = {
      overClientSecretEncrypted: current.clientSecretEncrypted,
    };
    if (!isAdmin) {
      if (actsAsServiceAccount(current)) {
        throw new ForbiddenError(ADMIN_ACCESS_REQUIRED_MESSAGE);
      }
      // Refused if an administrator binds it or adds the grant before the save.
      asJudged = {
        ...asJudged,
        overTokenIdentityUserId:
          current.tokenIdentityUserId !== undefined
            ? idOf(current.tokenIdentityUserId)
            : null,
        overAllowedGrantTypes: current.allowedGrantTypes,
      };
    }
    const clientSecret = generateClientSecret();
    const app = await repo.updateOwned(
      orgId,
      userId,
      appId,
      { clientSecretEncrypted: this.encryptionService.encrypt(clientSecret) },
      asJudged,
    );

    if (!app) {
      throw new NotFoundError('OAuth app not found');
    }

    // Tokens issued under the old secret must not outlive it. A failed revocation keeps
    // the new secret: putting the old one back would revive it, and a concurrent rotation
    // could restore a secret that was already replaced. The caller gets an error and
    // rotates again, which revokes again; a token minted while this ran is caught by the
    // secret recheck in generateTokens.
    await this.oauthTokenService.revokeAllTokensForApp(app.clientId);

    this.logger.info('OAuth app secret regenerated', {
      app_id: app._id,
      org_id: orgId,
    });

    notifyOwner(OAUTH_APP_SECRET_REGENERATED, orgId, userId, {
      subjectId: appId,
      name: app.name,
    });
    return {
      ...this.toAppResponse(app),
      clientSecret,
    };
  }

  /**
   * Suspend OAuth app
   */
  async suspendApp(
    appId: string,
    orgId: string,
    userId: string,
    isAdmin = false,
  ): Promise<OAuthAppResponse> {
    const app = await this.findManageable(orgId, userId, isAdmin, appId);

    if (!app) {
      throw new NotFoundError('OAuth app not found');
    }

    if (app.status === OAuthAppStatus.SUSPENDED) {
      throw new ConflictError('OAuth app is already suspended');
    }

    const updated = await this.setStatusAndRevokeTokens(
      orgId,
      app,
      OAuthAppStatus.SUSPENDED,
    );

    this.logger.info('OAuth app suspended', {
      app_id: updated._id,
      org_id: orgId,
    });

    notifyOwner(OAUTH_APP_SUSPENDED, orgId, app.createdBy, {
      subjectId: appId,
      name: app.name,
    });
    return this.toAppResponse(updated);
  }

  /**
   * Sets the status, which stops new tokens, then revokes the ones the app already issued: token
   * checks do not read the status, so those would work until they expire. A failed revocation
   * puts the previous status back, so the same call can be retried.
   */
  private async setStatusAndRevokeTokens(
    orgId: string,
    app: OAuthAppDto,
    status: OAuthAppStatus,
  ): Promise<OAuthAppDto> {
    const repo = getOAuthAppRepository();
    const previous = app.status;
    const updated = await repo.updateOwned(orgId, app.createdBy, app._id, {
      status,
    });
    if (!updated) {
      throw new NotFoundError('OAuth app not found');
    }
    try {
      await this.oauthTokenService.revokeAllTokensForApp(updated.clientId);
    } catch (error) {
      await repo.updateOwned(orgId, app.createdBy, app._id, {
        status: previous,
      });
      throw error;
    }
    return updated;
  }

  /**
   * Activate OAuth app
   */
  async activateApp(
    appId: string,
    orgId: string,
    userId: string,
    isAdmin = false,
  ): Promise<OAuthAppResponse> {
    const repo = getOAuthAppRepository();
    const app = await this.findManageable(orgId, userId, isAdmin, appId);

    if (!app) {
      throw new NotFoundError('OAuth app not found');
    }

    if (app.status === OAuthAppStatus.REVOKED) {
      throw new BadRequestError('Cannot activate a revoked app');
    }

    if (app.status === OAuthAppStatus.ACTIVE) {
      throw new ConflictError('OAuth app is already active');
    }

    const updated = await repo.updateOwned(orgId, app.createdBy, appId, {
      status: OAuthAppStatus.ACTIVE,
    });
    if (!updated) {
      throw new NotFoundError('OAuth app not found');
    }

    this.logger.info('OAuth app activated', {
      app_id: updated._id,
      org_id: orgId,
    });

    return this.toAppResponse(updated);
  }

  /**
   * Verify client credentials using timing-safe comparison
   * @see RFC 6749 Section 2.3 - Client Authentication
   */
  async verifyClientCredentials(
    clientId: string,
    clientSecret: string,
  ): Promise<OAuthAppDto> {
    // A missing secret is the client's mistake; hashing it would throw a TypeError, which reads as ours.
    if (typeof clientSecret !== 'string' || clientSecret === '') {
      throw new InvalidClientError('client_secret is required');
    }
    const app = await this.getAppByClientId(clientId);
    // A public client, or a deleted app whose secret was cleared, has none to match.
    if (!app.clientSecretEncrypted) {
      throw new InvalidClientError('Invalid client credentials');
    }

    const storedSecret = this.encryptionService.decrypt(
      app.clientSecretEncrypted,
    );

    // Use timing-safe comparison to prevent timing attacks
    // Hash both secrets with SHA-256 to get fixed-length buffers for comparison
    const hash = (secret: string) =>
      crypto.createHash('sha256').update(secret).digest();

    const storedHash = hash(storedSecret);
    const providedHash = hash(clientSecret);

    if (!crypto.timingSafeEqual(storedHash, providedHash)) {
      throw new InvalidClientError('Invalid client credentials');
    }

    return app;
  }

  /**
   * Validate redirect URI for an app
   */
  validateRedirectUriForApp(app: OAuthAppDto, redirectUri: string): void {
    // An app may keep what it already has registered, so only refuse what must never run.
    if (isScriptCapableRedirectUri(redirectUri)) {
      throw new InvalidRedirectUriError('redirect_uri scheme is not allowed', {
        providedUri: redirectUri,
      });
    }
    if (
      !app.redirectUris.includes(redirectUri) &&
      !app.redirectUris.some((r) => loopbackMatchesAnyPort(r, redirectUri))
    ) {
      throw new InvalidRedirectUriError(
        'redirect_uri does not match any registered URIs',
        { providedUri: redirectUri },
      );
    }
  }

  /**
   * Check if grant type is allowed for app
   */
  isGrantTypeAllowed(app: OAuthAppDto, grantType: string): boolean {
    // An instance app that holds client_credentials from before is still refused it.
    const grant = grantType as OAuthGrantType;
    if (grant === OAuthGrantType.CLIENT_CREDENTIALS && isInstanceApp(app)) {
      return false;
    }
    return app.allowedGrantTypes.includes(grant);
  }

  private validateRedirectUris(
    uris: string[],
    storedUris: string[] = [],
  ): void {
    for (const uri of uris) {
      if (ALLOWED_CUSTOM_REDIRECT_URIS.includes(uri)) {
        continue;
      }
      // Tightened rules apply to new values; an update must not lose a URI the app already has.
      if (storedUris.includes(uri) && !isScriptCapableRedirectUri(uri)) {
        continue;
      }
      try {
        const parsed = new URL(uri);
        if (
          parsed.protocol !== 'https:' &&
          !(
            LOOPBACK_HOSTS.has(parsed.hostname) &&
            !BLOCKED_REDIRECT_SCHEMES.has(parsed.protocol)
          )
        ) {
          throw new InvalidRedirectUriError(
            `Redirect URI must use HTTPS (HTTP or an app scheme only on loopback): ${uri}`,
          );
        }
        assertPlainRedirectUri(uri, parsed);
      } catch (error) {
        if (error instanceof InvalidRedirectUriError) throw error;
        throw new InvalidRedirectUriError(`Invalid redirect URI: ${uri}`);
      }
    }
  }

  /**
   * DCR and metadata document redirect URIs: HTTPS, loopback HTTP, or an app's own scheme
   * (RFC 8252 §7.1). An app scheme must look like one: reverse-domain (`com.example.app:/cb`)
   * or followed by `//` (`cursor://…`, `vscode://…`). That refuses `mailto:`, `tel:`, `sms:`
   * and the like, where the code would be handed to something that is not the client.
   */
  validateDcrRedirectUris(uris: string[]): void {
    for (const uri of uris) {
      let parsed: URL;
      try {
        parsed = new URL(uri);
      } catch {
        throw new InvalidRedirectUriError(`Invalid redirect URI: ${uri}`);
      }
      assertPlainRedirectUri(uri, parsed);
      const appScheme =
        parsed.protocol !== 'https:' && parsed.protocol !== 'http:';
      if (
        BLOCKED_REDIRECT_SCHEMES.has(parsed.protocol) ||
        (appScheme &&
          !parsed.protocol.includes('.') &&
          !uri.startsWith(`${parsed.protocol}//`))
      ) {
        throw new InvalidRedirectUriError(
          `Redirect URI scheme is not allowed: ${uri}`,
        );
      }
      if (parsed.protocol === 'http:') {
        const host = parsed.hostname.toLowerCase();
        if (
          host !== 'localhost' &&
          host !== '127.0.0.1' &&
          host !== '[::1]' &&
          host !== '::1'
        ) {
          throw new InvalidRedirectUriError(
            `http redirect URIs are only allowed on loopback: ${uri}`,
          );
        }
      }
    }
  }

  private validateGrantTypes(
    grantTypes: string[],
  ): asserts grantTypes is OAuthGrantType[] {
    const validGrantTypes = Object.values(OAuthGrantType);
    for (const grantType of grantTypes) {
      if (!validGrantTypes.includes(grantType as OAuthGrantType)) {
        throw new BadRequestError(`Invalid grant type: ${grantType}`);
      }
    }
  }

  /**
   * The app if the caller may see and stop it: one they created, or for an
   * administrator any app of the org. Writes after it name `app.createdBy` as
   * the owner, so an administrator's write still targets that exact app.
   *
   * For reading, suspending, activating, deleting and choosing the account the
   * app's tokens act as. Changing what an app is (redirect URIs, scopes,
   * knowledge limit, secret) stays with its creator: an administrator who could
   * change those on someone else's app could capture the codes of everyone
   * consenting to it, or mint tokens that act as its creator.
   */
  private findManageable(
    orgId: string,
    userId: string,
    isAdmin: boolean,
    appId: string,
  ): Promise<OAuthAppDto | null> {
    const repo = getOAuthAppRepository();
    return isAdmin
      ? repo.findInOrg(orgId, appId)
      : repo.findOwned(orgId, userId, appId);
  }

  private toAppResponse(app: OAuthAppDto): OAuthAppResponse {
    return {
      id: app._id,
      slug: app.slug,
      clientId: app.clientId,
      name: app.name,
      description: app.description,
      redirectUris: app.redirectUris,
      allowedGrantTypes: app.allowedGrantTypes,
      allowedScopes: withoutRetiredScopes(app.allowedScopes),
      status: app.status,
      logoUrl: app.logoUrl,
      homepageUrl: app.homepageUrl,
      privacyPolicyUrl: app.privacyPolicyUrl,
      termsOfServiceUrl: app.termsOfServiceUrl,
      isConfidential: app.isConfidential,
      accessTokenLifetime: app.accessTokenLifetime,
      refreshTokenLifetime: app.refreshTokenLifetime,
      knowledgeLimit: toKnowledgeLimit(app.knowledgeLimit),
      tokenIdentityUserId: app.tokenIdentityUserId?.toString(),
      createdBy: idOf(app.createdBy),
      createdAt: app.createdAt,
      updatedAt: app.updatedAt,
    };
  }
}
