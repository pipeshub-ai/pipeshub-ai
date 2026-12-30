/** What a connected app (an OAuth app or a personal access token) may see,
 * as its user picked it: whole apps and collections, record groups, and
 * folders or records with everything under them. The Python services bound
 * every search and every record reached by id to it. */
export interface KnowledgeLimit {
  apps: string[];
  recordGroups: string[];
  records: string[];
}

// Token Payload
export interface OAuthTokenPayload {
  userId: string;
  orgId: string;
  iss: string;
  exp: number;
  iat: number;
  jti: string;
  scope: string;
  client_id: string;
  tokenType: 'oauth';
  isRefreshToken?: true;
  /** Not a claim: the stored token's id, which token lists and revocation use. Set by verifyAccessToken. */
  tokenRowId?: string;
  fullName?: string;
  accountType?: string;
  createdBy?: string;
  /**
   * RFC 8693 section 4.1: the party acting on behalf of `userId`.
   *
   * Present only on a delegated token, where it names the service account
   * that obtained it. Nothing authorises on this claim — the token speaks as
   * `userId` and is checked as that person throughout — but it is what lets a
   * log, an introspection response or an incident review say who was really
   * calling.
   */
  act?: { sub: string };
  /**
   * The identity in `createdBy` is a service account, not a person.
   *
   * Present only on a client_credentials token whose application names the
   * service account it acts as. Nothing authorises on it: it is there so that
   * code which has to treat a machine identity differently from a colleague
   * can tell them apart without a second lookup.
   */
  actsAsServiceAccount?: true;
  /** Absent when the app may see everything its user can. */
  knowledgeLimit?: KnowledgeLimit;
  /** Access tokens: the resource (RFC 8707) the token is for, when its client named one. */
  aud?: string;
  /** Refresh tokens: the resource the access tokens it mints are for. */
  resource?: string;
  /** The agent registration this token was issued under; revoking the token revokes the registration. */
  agent_registration_id?: string;
}

// Generated Tokens Response
export interface GeneratedTokens {
  accessToken: string;
  /** The access token's `jti`, which is what identifies it in later logs. */
  jti: string;
  /** OAuthAccessToken document id, e.g. for a PAT list/revoke UI to
   * reference this token without ever seeing it again. */
  accessTokenId: string;
  refreshToken?: string;
  tokenType: string;
  expiresIn: number;
  scope: string;
  idToken?: string;
}

// Per-call overrides for GeneratedTokens.accessToken minting, used by
// personal access tokens: a fixed lifetime and user-given label rather
// than the issuing app's own accessTokenLifetime.
export interface GenerateTokensOptions {
  accessTokenLifetimeOverrideSeconds?: number;
  name?: string;
  // User grants only: PAT and service pseudo-apps store allowedScopes once
  // and validate each request themselves (the caller's role, and MCP_SCOPES).
  recheckAppScopes?: boolean;
  /** Stamps the token with the agent registration (`reg_…`) it was issued under. */
  agentRegistrationId?: string;
  /**
   * Mint this as a delegated token: `userId` keeps speaking as the person,
   * while this names the service account acting as them. See the `act` claim
   * on {@link OAuthTokenPayload}.
   */
  actorUserId?: string;
  knowledgeLimit?: KnowledgeLimit;
  /**
   * The limit the user agreed to, for tokens minted from their grant (a
   * code, a device approval, a refresh). Widening the app's limit later
   * leaves these tokens at it. `null` is no limit; left out, the token takes
   * the app's current limit.
   */
  grantedKnowledgeLimit?: KnowledgeLimit | null;
  /** The resource (RFC 8707) the tokens are for; see `OAuthTokenService.audienceFor`. */
  audience?: string;
  /** A refresh: what the new refresh token carries, when the access token was asked for with less (RFC 6749 §6). */
  refreshScopes?: string[];
  /** A refresh: the sign-in the tokens go on with; left out, a new refresh token starts one. */
  signInId?: string;
}

// Token Response (RFC 6749 compliant)
export interface TokenResponse {
  access_token: string;
  token_type: string;
  expires_in: number;
  refresh_token?: string;
  scope: string;
  /** RFC 8693 section 2.2.1: required on a token-exchange response. */
  issued_token_type?: string;
}

// Authorization Request Parameters
export interface AuthorizeRequest {
  response_type: 'code';
  client_id: string;
  redirect_uri: string;
  /** Left out: the app's allowed scopes (RFC 6749 §3.3, "a pre-defined default value"). */
  scope?: string;
  state: string;
  code_challenge?: string;
  code_challenge_method?: 'S256';
  nonce?: string;
  /** RFC 8707: checked here so the client hears of an unknown resource before consent. */
  resource?: string | string[];
}

// Token Request Parameters
export interface TokenRequest {
  grant_type:
    | 'authorization_code'
    | 'client_credentials'
    | 'refresh_token'
    | 'urn:ietf:params:oauth:grant-type:device_code'
    | 'urn:ietf:params:oauth:grant-type:token-exchange'
    | 'urn:workos:agent-auth:grant-type:claim'
    | 'urn:ietf:params:oauth:grant-type:jwt-bearer';
  code?: string;
  redirect_uri?: string;
  client_id: string;
  client_secret?: string;
  /** RFC 7523 client authentication (private_key_jwt): the assertion's type and the signed JWT. */
  client_assertion_type?: string;
  client_assertion?: string;
  refresh_token?: string;
  scope?: string;
  code_verifier?: string;
  device_code?: string;
  /** auth.md claim grant: the agent's claim_token. */
  claim_token?: string;
  /** RFC 7523: the identity assertion a claim grant returned. */
  assertion?: string;
  /** RFC 8693: the credential being exchanged — here, a service token. */
  subject_token?: string;
  subject_token_type?: string;
  /** The person the caller wants to act as, by user id or email address. */
  requested_subject?: string;
  /** RFC 8707: the resource the token is for (repeatable in a form body). */
  resource?: string | string[];
}

// Revoke Request
export interface RevokeRequest {
  token: string;
  token_type_hint?: 'access_token' | 'refresh_token';
  client_id: string;
  client_secret?: string;
}

// Introspect Request
export interface IntrospectRequest {
  token: string;
  token_type_hint?: 'access_token' | 'refresh_token';
  client_id: string;
  client_secret?: string;
}

// Introspect Response (RFC 7662)
export interface IntrospectResponse {
  active: boolean;
  scope?: string;
  client_id?: string;
  username?: string;
  token_type?: string;
  exp?: number;
  iat?: number;
  nbf?: number;
  user_id?: string;
  iss?: string;
  jti?: string;
}

// UserInfo Response (OIDC)
export interface UserInfoResponse {
  user_id: string;
  name?: string;
  given_name?: string;
  family_name?: string;
  email?: string;
  email_verified?: boolean;
  picture?: string;
  updated_at?: number;
}

// Create OAuth App Request
export interface CreateOAuthAppRequest {
  name: string;
  description?: string;
  redirectUris?: string[];
  allowedGrantTypes?: string[];
  allowedScopes: string[];
  homepageUrl?: string;
  privacyPolicyUrl?: string;
  termsOfServiceUrl?: string;
  isConfidential?: boolean;
  accessTokenLifetime?: number;
  refreshTokenLifetime?: number;
  knowledgeLimit?: KnowledgeLimit;
  /**
   * The service account this app's own tokens act as.
   *
   * Required when the app allows `client_credentials`, and ignored otherwise.
   * That grant has no person in it, so without this the app acts as whoever
   * created it — and an app created by an administrator would carry
   * administrator rights for as long as it exists.
   */
  tokenIdentityUserId?: string;
}

// Update OAuth App Request
export interface UpdateOAuthAppRequest {
  name?: string;
  description?: string;
  redirectUris?: string[];
  allowedGrantTypes?: string[];
  allowedScopes?: string[];
  homepageUrl?: string | null;
  privacyPolicyUrl?: string | null;
  termsOfServiceUrl?: string | null;
  accessTokenLifetime?: number;
  refreshTokenLifetime?: number;
  knowledgeLimit?: KnowledgeLimit | null;
}

// OAuth App Response (public data without secret)
export interface OAuthAppResponse {
  id: string;
  slug: string;
  clientId: string;
  name: string;
  description?: string;
  redirectUris: string[];
  allowedGrantTypes: string[];
  allowedScopes: string[];
  status: string;
  logoUrl?: string;
  homepageUrl?: string;
  privacyPolicyUrl?: string;
  termsOfServiceUrl?: string;
  isConfidential: boolean;
  accessTokenLifetime: number;
  refreshTokenLifetime: number;
  knowledgeLimit?: KnowledgeLimit;
  /**
   * The service account this app's own `client_credentials` tokens act as.
   *
   * Absent means the app has no service account and its tokens act as whoever
   * created it. Apps created since that became a requirement always have one;
   * an app registered before it may not, and those are the ones an
   * administrator still has to move.
   */
  tokenIdentityUserId?: string;
  /** The person who registered the app and manages it. */
  createdBy: string;
  /** Name and address of `createdBy`, on an administrator's list of every app in the org. */
  createdByName?: string;
  createdByEmail?: string;
  createdAt: Date;
  updatedAt: Date;
}

// OAuth App with Secret (returned only on creation/regeneration)
export interface OAuthAppWithSecret extends OAuthAppResponse {
  clientSecret: string;
}

// Consent Data (for authorization page)
export interface ConsentData {
  app: {
    name: string;
    description?: string;
    logoUrl?: string;
    homepageUrl?: string;
    privacyPolicyUrl?: string;
    isDynamic?: boolean;
    /** Host of a client metadata document client id: the only part of the app's identity it cannot choose. */
    clientIdHost?: string;
    /** Who registered an app that was not dynamically registered: a member can name an app anything. */
    registeredBy?: string;
    /** What the app's creator let it see; absent for everything the user can. */
    knowledgeLimit?: KnowledgeLimit;
  };
  scopes: Array<{
    name: string;
    description: string;
    category: string;
  }>;
  // Requested but outside the app's allowed scopes; shown, never granted.
  notGrantedScopes?: Array<{
    name: string;
    description: string;
    category: string;
  }>;
  user: {
    email: string;
    name?: string;
  };
  workspace?: {
    name: string;
  };
  redirectUri: string;
  state: string;
}

// Auth Code Exchange Result
export interface AuthCodeExchangeResult {
  userId: string;
  orgId: string;
  scopes: string[];
  knowledgeLimit?: KnowledgeLimit;
}

// OAuth Error Response (RFC 6749)
export interface OAuthErrorResponse {
  error: string;
  error_description?: string;
  error_uri?: string;
  state?: string;
}

// OAuth Protected Resource Metadata (RFC 9728)
export interface OAuthProtectedResourceMetadata {
  resource: string;
  authorization_servers: string[];
  scopes_supported: string[];
  bearer_methods_supported: string[];
  resource_documentation?: string;
  /** PipesHub first-party device client. Present when device grant is on and the instance has an org. */
  pipeshub_device_client_id?: string;
}

// OIDC Discovery Response
export interface OpenIDConfiguration {
  issuer: string;
  authorization_endpoint: string;
  token_endpoint: string;
  userinfo_endpoint: string;
  revocation_endpoint: string;
  introspection_endpoint: string;
  jwks_uri: string;
  registration_endpoint?: string;
  /** draft-ietf-oauth-client-id-metadata-document: an https URL may be used as client_id. */
  client_id_metadata_document_supported?: boolean;
  device_authorization_endpoint?: string;
  /** PipesHub first-party device client. Present when device grant is on and the instance has an org. */
  pipeshub_device_client_id?: string;
  /** auth.md agent registration. Present only where it is enabled. */
  agent_auth?: {
    skill: string;
    identity_endpoint: string;
    claim_endpoint: string;
    identity_types_supported: string[];
  };
  scopes_supported: string[];
  response_types_supported: string[];
  grant_types_supported: string[];
  token_endpoint_auth_methods_supported: string[];
  token_endpoint_auth_signing_alg_values_supported?: string[];
  revocation_endpoint_auth_methods_supported: string[];
  introspection_endpoint_auth_methods_supported: string[];
  subject_types_supported: string[];
  id_token_signing_alg_values_supported: string[];
  claims_supported: string[];
  code_challenge_methods_supported: string[];
}

// List Apps Query
export interface ListAppsQuery {
  page?: number;
  limit?: number;
  status?: string;
  search?: string;
  /** Only the apps this person created. */
  createdBy?: string;
}

// Paginated Response
export interface PaginatedResponse<T> {
  data: T[];
  pagination: {
    page: number;
    limit: number;
    total: number;
    totalPages: number;
  };
}

// Token List Item
export interface TokenListItem {
  id: string;
  tokenType: 'access' | 'refresh';
  userId?: string;
  scopes: string[];
  createdAt: Date;
  expiresAt: Date;
  isRevoked: boolean;
  name?: string;
  lastUsedAt?: Date;
  /** Absent when the token may see everything its user can. */
  knowledgeLimit?: KnowledgeLimit;
}

// Personal Access Tokens
/** Body of PATCH /personal-access-tokens/:tokenId; null lifts the limit. */
export interface UpdatePatKnowledgeLimitBody {
  knowledgeLimit: KnowledgeLimit | null;
}

export interface CreatePatRequest {
  name: string;
  scopes?: string[];
  /** Days until expiry; defaults to 30. */
  expiryDays?: 7 | 30 | 90 | 365;
  /** What the token may see; omit for everything the user can. */
  knowledgeLimit?: KnowledgeLimit;
}

export interface PatWithSecret {
  id: string;
  name: string;
  scopes: string[];
  createdAt: Date;
  expiresAt: Date;
  accessToken: string;
  knowledgeLimit?: KnowledgeLimit;
}

export interface PatListItem {
  id: string;
  name: string;
  scopes: string[];
  createdAt: Date;
  expiresAt: Date;
  lastUsedAt?: Date;
  knowledgeLimit?: KnowledgeLimit;
}

/**
 * A PAT as seen by an org admin — includes who it belongs to, since an
 * admin is looking across every member's tokens rather than just their
 * own (see `PatService.listAllTokens` / `GET /personal-access-tokens/admin`).
 */
export interface AdminPatListItem extends PatListItem {
  userId: string;
  ownerEmail?: string;
  ownerFullName?: string;
  /** True if the owning user has been deleted (or no longer resolves at
   * all) — the token still needs to be visible/revocable for cleanup,
   * even though there's no live account behind it. */
  ownerDeleted: boolean;
  /** True for a token that stopped working when its owner was removed. */
  isRevoked: boolean;
}

// Request with OAuth user info
export interface OAuthAuthenticatedRequest {
  oauthClient?: {
    clientId: string;
    orgId: string;
    scopes: string[];
  };
  oauthUser?: {
    userId: string;
    orgId: string;
    email: string;
  };
}

// JWK (JSON Web Key) - RFC 7517
export interface JWK {
  kty: 'RSA';
  use: 'sig';
  alg: 'RS256';
  kid: string;
  n: string;
  e: string;
}

// JWKS (JSON Web Key Set)
export interface JWKS {
  keys: JWK[];
}
