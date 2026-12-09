import type { AccessTokenDto, RefreshTokenDto } from '../oauth-token/types';
import type { OAuthAppStatus } from '../oauth-app/types';

/**
 * What a live access token tells the caller before the org is known. A store
 * that answers from a vetted function (`oauth.resolve_token`) returns exactly
 * these columns, so a caller may not rely on more.
 */
export type ResolvedAccessToken = Pick<
  AccessTokenDto,
  | '_id'
  | 'orgId'
  | 'userId'
  | 'clientId'
  | 'scopes'
  | 'expiresAt'
  | 'lastUsedAt'
  | 'knowledgeLimit'
>;

export type ResolvedRefreshToken = Pick<
  RefreshTokenDto,
  | '_id'
  | 'orgId'
  | 'userId'
  | 'clientId'
  | 'scopes'
  | 'expiresAt'
  | 'rotationCount'
>;

export interface ResolvedClient {
  orgId: string;
  appId: string;
  status: OAuthAppStatus;
}

/**
 * The only calls allowed without an org bound, for the OAuth
 * lookups (and `adoptDevice` and `adoptAgentClaim`, which run in the approver's org).
 * Each returns at most one row and a store must fail
 * closed (throw) when a key matches more than one.
 */
export interface IdentityLookup {
  /** A live (not revoked) access token by the SHA-256 of the token. */
  resolveToken(tokenHash: string): Promise<ResolvedAccessToken | null>;
  /** A live (not revoked) refresh token by the SHA-256 of the token. */
  resolveRefresh(tokenHash: string): Promise<ResolvedRefreshToken | null>;
  /**
   * The org that issued an authorization code, or null (unknown code, or a store that needs no answer). The token endpoint runs a
   * grant as this org, not the client's: a client is not tied to one org.
   */
  resolveCodeOrg(code: string, clientId: string): Promise<string | null>;
  /** The org of a live refresh token (raw token), or null. */
  resolveRefreshOrg(refreshToken: string): Promise<string | null>;
  /** The org that owns a client id (including the instance-wide first-party client). */
  resolveClient(clientId: string): Promise<ResolvedClient | null>;
  /** The org that holds a device authorization (raw device code, any status), or null. The token endpoint polls as this org. */
  resolveDeviceOrg(
    deviceCode: string,
    clientId: string,
  ): Promise<string | null>;
  /**
   * Runs with the approving person's org bound, before their user code is looked up: brings the pending, unexpired device
   * authorization with exactly this user code into that org when it is stored in another one. With one organisation it is
   * already there, so the default does nothing.
   */
  adoptDevice(userCode: string): Promise<void>;
  /** The org that holds an agent registration (raw claim token, any status), or null. The claim and its grant run as this org. */
  resolveAgentClaimOrg(claimToken: string): Promise<string | null>;
  /**
   * Runs with the signed-in person's org bound, before their claim link is read: brings the pending, unexpired agent registration
   * this claim link (raw attempt token) names, started for this email, into that org when it is stored in another one. With one
   * organisation it is already there, so the default does nothing.
   */
  adoptAgentClaim(attemptToken: string, email: string): Promise<void>;
}
