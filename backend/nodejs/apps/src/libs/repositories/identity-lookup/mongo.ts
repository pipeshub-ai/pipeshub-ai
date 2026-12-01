import { OAuthAccessToken } from '../../../modules/oauth_provider/schema/oauth.access_token.schema';
import { OAuthRefreshToken } from '../../../modules/oauth_provider/schema/oauth.refresh_token.schema';
import { OAuthApp } from '../../../modules/oauth_provider/schema/oauth.app.schema';
import { toPlain } from '../plain';
import type { AccessTokenDto, RefreshTokenDto } from '../oauth-token/types';
import type {
  IdentityLookup,
  ResolvedAccessToken,
  ResolvedClient,
  ResolvedRefreshToken,
} from './types';

export class MongoIdentityLookup implements IdentityLookup {
  async resolveToken(tokenHash: string): Promise<ResolvedAccessToken | null> {
    // Lean: hydrating a document drops a knowledgeLimit that is not an object, and a missing
    // limit reads as everything the owner can see. The caller must see it to refuse it.
    const row = await OAuthAccessToken.findOne({
      tokenHash: { $eq: tokenHash },
      isRevoked: { $eq: false },
    }).lean();
    if (!row) {
      return null;
    }
    const t = toPlain<AccessTokenDto>(row);
    return {
      _id: t._id,
      orgId: t.orgId,
      userId: t.userId,
      clientId: t.clientId,
      scopes: t.scopes,
      expiresAt: t.expiresAt,
      lastUsedAt: t.lastUsedAt,
      // Passed on as stored, even when malformed, so the caller can refuse it.
      ...(t.knowledgeLimit != null ? { knowledgeLimit: t.knowledgeLimit } : {}),
    };
  }

  async resolveRefresh(
    tokenHash: string,
  ): Promise<ResolvedRefreshToken | null> {
    const row = await OAuthRefreshToken.findOne({
      tokenHash: { $eq: tokenHash },
      isRevoked: { $eq: false },
    });
    if (!row) {
      return null;
    }
    const t = toPlain<RefreshTokenDto>(row);
    return {
      _id: t._id,
      orgId: t.orgId,
      userId: t.userId,
      clientId: t.clientId,
      scopes: t.scopes,
      expiresAt: t.expiresAt,
      rotationCount: t.rotationCount,
    };
  }

  // Mongo needs no org to run a grant.
  resolveCodeOrg(): Promise<string | null> {
    return Promise.resolve(null);
  }

  resolveRefreshOrg(): Promise<string | null> {
    return Promise.resolve(null);
  }

  resolveDeviceOrg(): Promise<string | null> {
    return Promise.resolve(null);
  }

  // Mongo device rows are not stored per org.
  adoptDevice(): Promise<void> {
    return Promise.resolve();
  }

  resolveAgentClaimOrg(): Promise<string | null> {
    return Promise.resolve(null);
  }

  // Mongo agent registrations are not stored per org.
  adoptAgentClaim(): Promise<void> {
    return Promise.resolve();
  }

  async resolveClient(clientId: string): Promise<ResolvedClient | null> {
    const app = await OAuthApp.findOne({
      clientId: { $eq: clientId },
      isDeleted: false,
    })
      .select('orgId status')
      .lean()
      .exec();
    return app
      ? { orgId: String(app.orgId), appId: String(app._id), status: app.status }
      : null;
  }
}
