import mongoose, { Types } from 'mongoose';
import { OAuthApp } from '../../../modules/oauth_provider/schema/oauth.app.schema';
import {
  FIRST_PARTY_DEVICE_CLIENT_ID,
  INGEST_APP_CLIENT_ID_PREFIX,
  PAT_APP_CLIENT_ID_PREFIX,
  SERVICE_TOKEN_APP_CLIENT_ID_PREFIX,
} from '../../../modules/oauth_provider/constants/constants';
import type { KnowledgeLimit } from '../../../modules/oauth_provider/types/oauth.types';
import { ConflictError } from '../../errors/http.errors';
import { storedKnowledgeLimitFilter } from '../../../modules/oauth_provider/types/knowledge_limit';
import { mapMongoError } from '../mongo';
import { toPlain } from '../plain';
import {
  APP_OWNER_FORMAT,
  NO_APP_CREATOR,
  OAuthAppStatus,
  OAuthGrantType,
  type NewOAuthApp,
  type OAuthAppDto,
  type OAuthAppPatch,
  type OAuthAppRetentionRow,
  type OAuthAppRepository,
  type OrgAppListQuery,
  type OwnedAppListQuery,
  type UpdateOwnedOptions,
} from './types';

const oid = (id: string): Types.ObjectId => new Types.ObjectId(id);
const ID_FIELDS = new Set(['tokenIdentityUserId', 'deletedBy']);

/** Not an internal client: the per-org personal-token and service-token apps, the first-party device app, push clients. */
const notInternalClient = (): Record<string, unknown> => ({
  clientId: {
    $nin: [FIRST_PARTY_DEVICE_CLIENT_ID],
    $not: new RegExp(
      `^(?:${PAT_APP_CLIENT_ID_PREFIX}|${SERVICE_TOKEN_APP_CLIENT_ID_PREFIX}|${INGEST_APP_CLIENT_ID_PREFIX})`,
    ),
  },
});

/**
 * The apps a person manages in Developer Settings (index `{orgId, createdBy, isDeleted, createdAt}`); without a
 * creator, every such app of the org.
 */
const ownedFilter = (
  orgId: string,
  userId?: string,
): Record<string, unknown> => ({
  orgId: oid(orgId),
  isDeleted: false,
  ...(userId !== undefined && { createdBy: oid(userId) }),
  ...notInternalClient(),
  isDynamic: { $ne: true },
});

/** Live apps the user created whose own `client_credentials` tokens act as them: no service account named. */
const actingAsCreatorFilter = (
  orgId: string,
  userId: string,
): Record<string, unknown> => ({
  orgId: oid(orgId),
  createdBy: oid(userId),
  isDeleted: false,
  allowedGrantTypes: OAuthGrantType.CLIENT_CREDENTIALS,
  tokenIdentityUserId: null,
});

export class MongoOAuthAppRepository implements OAuthAppRepository {
  async create(input: NewOAuthApp): Promise<OAuthAppDto> {
    try {
      const app = await OAuthApp.create({
        ...input,
        ownerFormat: APP_OWNER_FORMAT,
        orgId: oid(input.orgId),
        createdBy: oid(input.createdBy),
        ...(input.tokenIdentityUserId !== undefined && {
          tokenIdentityUserId: oid(input.tokenIdentityUserId),
        }),
      });
      return toPlain<OAuthAppDto>(app);
    } catch (error) {
      throw mapMongoError(error);
    }
  }

  async findOwned(
    orgId: string,
    userId: string,
    appId: string,
  ): Promise<OAuthAppDto | null> {
    const app = await OAuthApp.findOne({
      _id: oid(appId),
      ...ownedFilter(orgId, userId),
    });
    return app ? toPlain<OAuthAppDto>(app) : null;
  }

  async listOwned(
    orgId: string,
    userId: string,
    q: OwnedAppListQuery,
  ): Promise<{ rows: OAuthAppDto[]; total: number }> {
    return this.listWhere(ownedFilter(orgId, userId), q);
  }

  async findInOrg(orgId: string, appId: string): Promise<OAuthAppDto | null> {
    const app = await OAuthApp.findOne({
      _id: oid(appId),
      ...ownedFilter(orgId),
    });
    return app ? toPlain<OAuthAppDto>(app) : null;
  }

  async listInOrg(
    orgId: string,
    q: OrgAppListQuery,
  ): Promise<{ rows: OAuthAppDto[]; total: number }> {
    return this.listWhere(ownedFilter(orgId, q.createdBy), q);
  }

  private async listWhere(
    filter: Record<string, unknown>,
    q: OwnedAppListQuery,
  ): Promise<{ rows: OAuthAppDto[]; total: number }> {
    if (q.status) {
      filter.status = { $eq: q.status };
    }
    if (q.search) {
      // Escape special regex characters to prevent ReDoS attacks
      const escapedSearch = q.search.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      filter.$or = [
        { name: { $regex: escapedSearch, $options: 'i' } },
        { description: { $regex: escapedSearch, $options: 'i' } },
      ];
    }
    const [apps, total] = await Promise.all([
      OAuthApp.find(filter)
        .sort({ createdAt: -1, _id: -1 })
        .skip(q.skip)
        .limit(q.limit)
        .exec(),
      OAuthApp.countDocuments(filter),
    ]);
    return { rows: apps.map((a) => toPlain<OAuthAppDto>(a)), total };
  }

  async updateOwned(
    orgId: string,
    userId: string,
    appId: string,
    patch: OAuthAppPatch,
    opts?: UpdateOwnedOptions,
  ): Promise<OAuthAppDto | null> {
    const app = await OAuthApp.findOne({
      _id: oid(appId),
      ...ownedFilter(orgId, userId),
    });
    if (!app) {
      return null;
    }
    const target = app as unknown as Record<string, unknown>;
    for (const [key, value] of Object.entries(patch)) {
      target[key] =
        ID_FIELDS.has(key) && typeof value === 'string' ? oid(value) : value;
    }
    const over: Record<string, unknown> = {};
    if (opts && 'overKnowledgeLimit' in opts) {
      Object.assign(over, storedKnowledgeLimitFilter(opts.overKnowledgeLimit));
    }
    const exactGrants = opts?.overAllowedGrantTypes;
    const hasGrant = opts?.overClientCredentials;
    if (exactGrants !== undefined && hasGrant !== undefined) {
      over.allowedGrantTypes = {
        $eq: exactGrants,
        ...(hasGrant
          ? { $all: [OAuthGrantType.CLIENT_CREDENTIALS] }
          : { $ne: OAuthGrantType.CLIENT_CREDENTIALS }),
      };
    } else if (exactGrants !== undefined) {
      over.allowedGrantTypes = exactGrants;
    } else if (hasGrant !== undefined) {
      over.allowedGrantTypes = hasGrant
        ? OAuthGrantType.CLIENT_CREDENTIALS
        : { $ne: OAuthGrantType.CLIENT_CREDENTIALS };
    }
    if (opts?.overAllowedScopes !== undefined) {
      over.allowedScopes = opts.overAllowedScopes;
    }
    if (opts?.overTokenIdentityUserId !== undefined) {
      over.tokenIdentityUserId =
        opts.overTokenIdentityUserId === null
          ? null
          : oid(opts.overTokenIdentityUserId);
    }
    if (opts?.overClientSecretEncrypted !== undefined) {
      over.clientSecretEncrypted = { $eq: opts.overClientSecretEncrypted };
    }
    if (Object.keys(over).length > 0) {
      app.$where = over;
    }
    try {
      await app.save();
    } catch (error) {
      // A patch that sets a list makes Mongoose report the same missed match as a VersionError.
      const missed =
        error instanceof mongoose.Error.DocumentNotFoundError ||
        (error instanceof mongoose.Error.VersionError &&
          Object.keys(over).length > 0);
      if (missed) {
        if (opts?.ignoreStale) return toPlain<OAuthAppDto>(app);
        throw new ConflictError(
          'This application changed while you were editing it. Reload it and save again.',
        );
      }
      throw mapMongoError(error);
    }
    return toPlain<OAuthAppDto>(app);
  }

  async findLiveByClientId(clientId: string): Promise<OAuthAppDto | null> {
    const app = await OAuthApp.findOne({
      clientId: { $eq: clientId },
      isDeleted: false,
    });
    return app ? toPlain<OAuthAppDto>(app) : null;
  }

  async findLiveAllowedScopes(clientId: string): Promise<{
    allowedScopes: string[];
    knowledgeLimit?: KnowledgeLimit;
    clientSecretEncrypted: string;
    tokenIdentityUserId?: string;
  } | null> {
    const app = await OAuthApp.findOne({
      clientId: { $eq: clientId },
      isDeleted: false,
    })
      .select(
        'allowedScopes knowledgeLimit clientSecretEncrypted tokenIdentityUserId',
      )
      .lean()
      .exec();
    return app
      ? {
          allowedScopes: app.allowedScopes,
          clientSecretEncrypted: app.clientSecretEncrypted,
          ...(app.knowledgeLimit !== undefined && {
            knowledgeLimit: app.knowledgeLimit,
          }),
          ...(app.tokenIdentityUserId && {
            tokenIdentityUserId: String(app.tokenIdentityUserId),
          }),
        }
      : null;
  }

  async findLiveIdentity(
    clientId: string,
  ): Promise<{ createdBy: string; tokenIdentityUserId?: string } | null> {
    const app = await OAuthApp.findOne({ clientId, isDeleted: false })
      .select('createdBy tokenIdentityUserId')
      .lean()
      .exec();
    return app ? toPlain(app) : null;
  }

  async findByClientId(clientId: string): Promise<OAuthAppDto | null> {
    const app = await OAuthApp.findOne({ clientId: { $eq: clientId } });
    return app ? toPlain<OAuthAppDto>(app) : null;
  }

  async addAllowedScopes(id: string, scopes: string[]): Promise<void> {
    await OAuthApp.updateOne(
      { _id: id },
      { $addToSet: { allowedScopes: { $each: scopes } } },
    );
  }

  async disownInstanceApps(
    orgId: string,
    dynamicClientOrgId: string,
  ): Promise<number> {
    const apps = await OAuthApp.find({
      orgId: oid(orgId),
      ownerFormat: null,
      $or: [{ isDynamic: true }, { clientId: FIRST_PARTY_DEVICE_CLIENT_ID }],
    })
      .select('_id')
      .lean<{ _id: Types.ObjectId }[]>();
    // The marker goes in the same write as every change it certifies: a write that fails leaves the
    // app unmarked, so the next run repairs it.
    if (apps.length > 0) {
      await OAuthApp.updateMany(
        { _id: { $in: apps.map((a) => a._id) } },
        {
          $set: {
            createdBy: oid(NO_APP_CREATOR),
            ownerFormat: APP_OWNER_FORMAT,
            orgId: oid(dynamicClientOrgId),
          },
        },
      );
    }
    if (dynamicClientOrgId === orgId) return apps.length;
    // A device app an earlier release already marked still sits in `orgId`; it moves without counting twice. One an older
    // process stored after the find above is unmarked, so the same write marks it: once moved, a later run would not see it.
    const { modifiedCount } = await OAuthApp.updateMany(
      {
        orgId: oid(orgId),
        clientId: FIRST_PARTY_DEVICE_CLIENT_ID,
        _id: { $nin: apps.map((a) => a._id) },
      },
      {
        $set: {
          createdBy: oid(NO_APP_CREATOR),
          ownerFormat: APP_OWNER_FORMAT,
          orgId: oid(dynamicClientOrgId),
        },
      },
    );
    // Each app once, as PostgreSQL's one UPDATE counts.
    return apps.length + modifiedCount;
  }

  async setDynamicGrant(
    orgId: string,
    id: string,
    grant: Pick<OAuthAppDto, 'allowedScopes' | 'allowedGrantTypes'>,
  ): Promise<void> {
    await OAuthApp.updateOne(
      { _id: oid(id), orgId: oid(orgId), isDynamic: true, isDeleted: false },
      {
        $set: {
          allowedScopes: grant.allowedScopes,
          allowedGrantTypes: grant.allowedGrantTypes,
        },
      },
    );
  }

  async listIngestClientIds(
    orgId: string,
    options?: { removed?: boolean },
  ): Promise<string[]> {
    const apps = await OAuthApp.find({
      orgId: oid(orgId),
      clientId: new RegExp(`^${INGEST_APP_CLIENT_ID_PREFIX}`),
      ...(options?.removed === true ? {} : { isDeleted: false }),
    })
      .select('clientId')
      .lean()
      .exec();
    return apps.map((a) => a.clientId);
  }

  async softDeleteIngestClient(
    orgId: string,
    clientId: string,
    deletedBy: string | null,
    options?: { detach?: boolean },
  ): Promise<void> {
    if (!clientId.startsWith(INGEST_APP_CLIENT_ID_PREFIX)) return;
    await OAuthApp.updateOne(
      { orgId: oid(orgId), clientId: { $eq: clientId }, isDeleted: false },
      {
        $set: {
          isDeleted: true,
          status: OAuthAppStatus.REVOKED,
          deletedBy: deletedBy === null ? null : oid(deletedBy),
          deletedAt: Date.now(),
          clientSecretEncrypted: '',
        },
        ...(options?.detach === true
          ? { $unset: { tokenIdentityUserId: 1 as const } }
          : {}),
      },
    );
  }

  async detachIngestClients(orgId: string, userId: string): Promise<void> {
    await OAuthApp.updateMany(
      {
        orgId: oid(orgId),
        tokenIdentityUserId: oid(userId),
        clientId: new RegExp(`^${INGEST_APP_CLIENT_ID_PREFIX}`),
        isDeleted: true,
      },
      { $unset: { tokenIdentityUserId: 1 as const } },
    );
  }

  async listClientIdsActingAs(userId: string): Promise<string[]> {
    const apps = await OAuthApp.find({
      tokenIdentityUserId: userId,
      isDeleted: false,
    })
      .select('clientId')
      .lean()
      .exec();
    return apps.map((a) => a.clientId);
  }

  async listClientIdsActingAsCreator(
    orgId: string,
    userId: string,
  ): Promise<string[]> {
    const apps = await OAuthApp.find(actingAsCreatorFilter(orgId, userId))
      .select('clientId')
      .lean()
      .exec();
    return apps.map((a) => a.clientId);
  }

  async listClientCredentialsAppsCreatedBy(
    orgId: string,
    userId: string,
  ): Promise<Array<{ _id: string; clientId: string }>> {
    const apps = await OAuthApp.find({
      ...ownedFilter(orgId, userId),
      allowedGrantTypes: OAuthGrantType.CLIENT_CREDENTIALS,
    })
      .select('clientId')
      .lean()
      .exec();
    return apps.map((a) => ({ _id: String(a._id), clientId: a.clientId }));
  }

  async softDeleteActingAsCreator(
    orgId: string,
    userId: string,
    deletedBy: string | null,
  ): Promise<void> {
    await OAuthApp.updateMany(actingAsCreatorFilter(orgId, userId), {
      $set: {
        isDeleted: true,
        status: OAuthAppStatus.REVOKED,
        deletedBy: deletedBy === null ? null : oid(deletedBy),
        deletedAt: Date.now(),
        clientSecretEncrypted: '',
      },
    });
  }

  async transferCreatedBy(
    orgId: string,
    fromUserId: string,
    toUserId: string,
  ): Promise<void> {
    await OAuthApp.updateMany(
      { orgId: oid(orgId), createdBy: oid(fromUserId), isDeleted: false },
      { $set: { createdBy: oid(toUserId) } },
    );
  }

  async listClientSecrets(
    orgId: string,
  ): Promise<Array<{ id: string; clientSecretEncrypted: string }>> {
    const apps = await OAuthApp.find({
      orgId: oid(orgId),
      clientSecretEncrypted: { $ne: '' },
    })
      .select('clientSecretEncrypted')
      .sort({ _id: 1 })
      .lean()
      .exec();
    return apps.map((app) => ({
      id: String(app._id),
      clientSecretEncrypted: app.clientSecretEncrypted,
    }));
  }

  async replaceClientSecret(
    orgId: string,
    id: string,
    expected: string,
    next: string,
  ): Promise<boolean> {
    if (!Types.ObjectId.isValid(id)) return false;
    const result = await OAuthApp.updateOne(
      { _id: oid(id), orgId: oid(orgId), clientSecretEncrypted: expected },
      { $set: { clientSecretEncrypted: next } },
    );
    return result.modifiedCount === 1;
  }

  async pageForRetention(
    orgId: string,
    q: { after?: string; limit: number },
  ): Promise<OAuthAppRetentionRow[]> {
    if (q.after !== undefined && !Types.ObjectId.isValid(q.after)) return [];
    const apps = await OAuthApp.find({
      orgId: oid(orgId),
      ...(q.after !== undefined ? { _id: { $gt: oid(q.after) } } : {}),
    })
      .select('_id clientId isDeleted isDynamic deletedAt createdAt updatedAt')
      .sort({ _id: 1 })
      .limit(q.limit)
      .lean<
        {
          _id: Types.ObjectId;
          clientId: string;
          isDeleted?: boolean;
          isDynamic?: boolean;
          deletedAt?: number;
          createdAt: Date;
          updatedAt: Date;
        }[]
      >()
      .exec();
    return apps.map((a) => ({
      id: String(a._id),
      clientId: a.clientId,
      isDeleted: a.isDeleted === true,
      isDynamic: a.isDynamic === true,
      ...(typeof a.deletedAt === 'number' && { deletedAt: a.deletedAt }),
      createdAt: a.createdAt,
      updatedAt: a.updatedAt,
    }));
  }

  async hardDelete(orgId: string, id: string): Promise<boolean> {
    if (!Types.ObjectId.isValid(id)) return false;
    const { deletedCount } = await OAuthApp.deleteOne({
      _id: oid(id),
      orgId: oid(orgId),
    });
    return deletedCount === 1;
  }
}
