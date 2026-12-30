/**
 * PostgreSQL implementation of the OAuth app repository (`DOC_STORE=postgres`). Every statement names the org first; a call that
 * holds only a client id runs as the install's organisation (see pg-org.ts). The slug counter and the app are one unit, so a
 * create that rolls back gives its number back.
 */
import type { KnowledgeLimit } from '../../../modules/oauth_provider/types/oauth.types';
import slugify from 'slug';
import {
  FIRST_PARTY_DEVICE_CLIENT_ID,
  INGEST_APP_CLIENT_ID_PREFIX,
  PAT_APP_CLIENT_ID_PREFIX,
  SERVICE_TOKEN_APP_CLIENT_ID_PREFIX,
} from '../../../modules/oauth_provider/constants/constants';
import { stripNul } from '../strip-nul';
import {
  Params,
  fill,
  likeEscape,
  newObjectId,
  oidOf,
  inUnit,
} from '../pg-util';
import {
  clientOrg,
  goodKey,
  inKeyUnit,
  inOrgUnit,
  instanceClientOrg,
} from './pg-org';
import { forEnumeratedOrg } from '../../context/orgContext';
import { outsideUnit } from '../../db';
import {
  APP_OWNER_FORMAT,
  NO_APP_CREATOR,
  OAuthAppStatus,
  type NewOAuthApp,
  type OAuthAppDto,
  type OAuthAppPatch,
  type OAuthAppRetentionRow,
  type OAuthAppRepository,
  type OrgAppListQuery,
  type OwnedAppListQuery,
  type UpdateOwnedOptions,
} from './types';
import { ConflictError } from '../errors';
import type { Importable, ImportStats, NeutralDoc } from '../import';
import { importOAuthAppDocs } from './pg-import';
import { kernelTx } from '../pg';
import type { Tx } from '../uow';

interface AppRow {
  id: string;
  slug: string;
  client_id: string;
  client_secret_encrypted: string;
  name: string;
  description: string | null;
  org_id: string;
  created_by: string;
  token_identity_user_id: string | null;
  redirect_uris: string[];
  allowed_grant_types: OAuthAppDto['allowedGrantTypes'];
  allowed_scopes: string[];
  status: OAuthAppStatus;
  logo_url: string | null;
  homepage_url: string | null;
  privacy_policy_url: string | null;
  terms_of_service_url: string | null;
  is_confidential: boolean;
  is_dynamic: boolean;
  owner_format: number | null;
  access_token_lifetime: number;
  refresh_token_lifetime: number;
  knowledge_limit: KnowledgeLimit | null;
  is_deleted: boolean;
  deleted_by: string | null;
  deleted_at: string | null;
  version: number;
  created_at: Date;
  updated_at: Date;
}

const COLS = `id, slug, client_id, client_secret_encrypted, name, description, org_id, created_by, token_identity_user_id, redirect_uris,
  allowed_grant_types, allowed_scopes, status, logo_url, homepage_url, privacy_policy_url, terms_of_service_url, is_confidential, is_dynamic,
  access_token_lifetime, refresh_token_lifetime, knowledge_limit, is_deleted, deleted_by, deleted_at, version, created_at, updated_at, owner_format`;

/** The optional text fields of the stored row: a NULL column is a key left out, as an unset field was. */
const OPTIONAL: Array<[keyof AppRow, keyof OAuthAppDto]> = [
  ['description', 'description'],
  ['token_identity_user_id', 'tokenIdentityUserId'],
  ['logo_url', 'logoUrl'],
  ['homepage_url', 'homepageUrl'],
  ['privacy_policy_url', 'privacyPolicyUrl'],
  ['terms_of_service_url', 'termsOfServiceUrl'],
  ['deleted_by', 'deletedBy'],
  ['owner_format', 'ownerFormat'],
];

export function appDto(r: AppRow): OAuthAppDto {
  const o: Record<string, unknown> = {
    _id: r.id,
    slug: r.slug,
    clientId: r.client_id,
    clientSecretEncrypted: r.client_secret_encrypted,
    name: r.name,
    orgId: r.org_id,
    createdBy: r.created_by,
    redirectUris: r.redirect_uris,
    allowedGrantTypes: r.allowed_grant_types,
    allowedScopes: r.allowed_scopes,
    status: r.status,
    isConfidential: r.is_confidential,
    isDynamic: r.is_dynamic,
    accessTokenLifetime: r.access_token_lifetime,
    refreshTokenLifetime: r.refresh_token_lifetime,
    isDeleted: r.is_deleted,
    createdAt: r.created_at,
    updatedAt: r.updated_at,
    __v: r.version,
  };
  for (const [col, key] of OPTIONAL) if (r[col] !== null) o[key] = r[col];
  if (r.knowledge_limit !== null) o.knowledgeLimit = r.knowledge_limit;
  if (r.deleted_at !== null) o.deletedAt = Number(r.deleted_at);
  return o as unknown as OAuthAppDto;
}

/** patch key -> [column, replaces an array]. An array replaced counts as a new revision, as a document save did. */
const PATCH: Record<string, [string, boolean]> = {
  name: ['name', false],
  description: ['description', false],
  redirectUris: ['redirect_uris', true],
  allowedGrantTypes: ['allowed_grant_types', true],
  allowedScopes: ['allowed_scopes', true],
  homepageUrl: ['homepage_url', false],
  privacyPolicyUrl: ['privacy_policy_url', false],
  termsOfServiceUrl: ['terms_of_service_url', false],
  accessTokenLifetime: ['access_token_lifetime', false],
  refreshTokenLifetime: ['refresh_token_lifetime', false],
  knowledgeLimit: ['knowledge_limit', false],
  clientSecretEncrypted: ['client_secret_encrypted', false],
  status: ['status', false],
  isDeleted: ['is_deleted', false],
  deletedBy: ['deleted_by', false],
  deletedAt: ['deleted_at', false],
  tokenIdentityUserId: ['token_identity_user_id', false],
};

/**
 * The apps a person manages in Developer Settings: theirs, live, not an internal or dynamically registered client.
 * Without a creator, every such app of the org.
 */
function owned(p: Params, orgId: string, userId?: string): string {
  const creator =
    userId === undefined ? '' : ` AND created_by = ${p.add(userId)}`;
  return `org_id = ${p.add(orgId)}${creator} AND NOT is_deleted AND NOT is_dynamic AND client_id <> ${p.add(FIRST_PARTY_DEVICE_CLIENT_ID)}
    AND NOT starts_with(client_id, ${p.add(PAT_APP_CLIENT_ID_PREFIX)}) AND NOT starts_with(client_id, ${p.add(SERVICE_TOKEN_APP_CLIENT_ID_PREFIX)}) AND NOT starts_with(client_id, ${p.add(INGEST_APP_CLIENT_ID_PREFIX)})`;
}

/** Live apps the user created whose own `client_credentials` tokens act as them: no service account named. */
const ACTING_AS_CREATOR = `org_id = $1 AND created_by = $2 AND NOT is_deleted AND token_identity_user_id IS NULL
  AND 'client_credentials' = ANY(allowed_grant_types)`;

export class PgOAuthAppRepository implements OAuthAppRepository, Importable {
  /** The migration copy: documents as they were stored (see ./pg-import.ts). */
  importBatch(
    _collection: string,
    docs: NeutralDoc[],
    tx: Tx,
  ): Promise<ImportStats> {
    return importOAuthAppDocs(kernelTx(tx), docs);
  }
  async create(input: NewOAuthApp): Promise<OAuthAppDto> {
    const i = stripNul(input, 'oauth-app', 'app');
    return inOrgUnit(i.orgId, undefined, true, async (k) => {
      const { rows: n } = await k.query<{ n: number }>(
        `/* pipeshub:oauth.app_slug */ INSERT INTO identity.slug_counters (org_id, kind, next_value) VALUES ($1, 'OAuthApp', 1001)
           ON CONFLICT (org_id, kind) DO UPDATE SET next_value = identity.slug_counters.next_value + 1 RETURNING next_value AS n`,
        [k.orgId],
      );
      const now = new Date();
      const { rows } = await k.query<AppRow>(
        fill(
          `/* pipeshub:oauth.app_create */ INSERT INTO oauth.apps (org_id, id, slug, client_id, client_secret_encrypted, name, description, created_by,
           redirect_uris, allowed_grant_types, allowed_scopes, status, logo_url, homepage_url, privacy_policy_url, terms_of_service_url,
           is_confidential, is_dynamic, access_token_lifetime, refresh_token_lifetime, knowledge_limit, created_at, updated_at, token_identity_user_id, owner_format)
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18, $19, $20, $21, $22, $22, $23, $24) RETURNING @{M0}`,
          { M0: COLS },
        ),
        [
          k.orgId,
          newObjectId(),
          slugify(`OAuthApp-${String(n[0]?.n)}`),
          i.clientId,
          i.clientSecretEncrypted,
          i.name,
          i.description ?? null,
          i.createdBy,
          i.redirectUris,
          i.allowedGrantTypes,
          i.allowedScopes,
          i.status ?? OAuthAppStatus.ACTIVE,
          i.logoUrl ?? null,
          i.homepageUrl ?? null,
          i.privacyPolicyUrl ?? null,
          i.termsOfServiceUrl ?? null,
          i.isConfidential,
          i.isDynamic ?? false,
          i.accessTokenLifetime ?? 3600,
          i.refreshTokenLifetime ?? 2592000,
          i.knowledgeLimit ?? null,
          now,
          i.tokenIdentityUserId ?? null,
          APP_OWNER_FORMAT,
        ],
      );
      return appDto(rows[0] as AppRow);
    });
  }

  async findOwned(
    orgId: string,
    userId: string,
    appId: string,
  ): Promise<OAuthAppDto | null> {
    const id = oidOf(appId);
    const user = oidOf(userId);
    if (!id || !user) return null;
    return inOrgUnit(orgId, undefined, false, async (k) => {
      const p = new Params();
      const where = owned(p, k.orgId, user);
      const { rows } = await k.query<AppRow>(
        fill(
          `/* pipeshub:oauth.app_find_owned */ SELECT @{M0} FROM oauth.apps WHERE @{M1} AND id = @{M2}`,
          { M0: COLS, M1: where, M2: p.add(id) },
        ),
        p.values,
      );
      return rows[0] ? appDto(rows[0]) : null;
    });
  }

  async listOwned(
    orgId: string,
    userId: string,
    q: OwnedAppListQuery,
  ): Promise<{ rows: OAuthAppDto[]; total: number }> {
    const user = oidOf(userId);
    if (!user) return { rows: [], total: 0 };
    return this.listWhere(orgId, user, q);
  }

  async findInOrg(orgId: string, appId: string): Promise<OAuthAppDto | null> {
    const id = oidOf(appId);
    if (!id) return null;
    return inOrgUnit(orgId, undefined, false, async (k) => {
      const p = new Params();
      const where = owned(p, k.orgId);
      const { rows } = await k.query<AppRow>(
        fill(
          `/* pipeshub:oauth.app_find_in_org */ SELECT @{M0} FROM oauth.apps WHERE @{M1} AND id = @{M2}`,
          { M0: COLS, M1: where, M2: p.add(id) },
        ),
        p.values,
      );
      return rows[0] ? appDto(rows[0]) : null;
    });
  }

  async listInOrg(
    orgId: string,
    q: OrgAppListQuery,
  ): Promise<{ rows: OAuthAppDto[]; total: number }> {
    if (q.createdBy === undefined) return this.listWhere(orgId, undefined, q);
    const user = oidOf(q.createdBy);
    if (!user) return { rows: [], total: 0 };
    return this.listWhere(orgId, user, q);
  }

  private listWhere(
    orgId: string,
    user: string | undefined,
    q: OwnedAppListQuery,
  ): Promise<{ rows: OAuthAppDto[]; total: number }> {
    return inOrgUnit(orgId, undefined, false, async (k) => {
      const p = new Params();
      let where = owned(p, k.orgId, user);
      if (q.status) where += ` AND status = ${p.add(q.status)}`;
      if (q.search) {
        const like = p.add(`%${likeEscape(q.search)}%`);
        where += ` AND (name ILIKE ${like} OR description ILIKE ${like})`;
      }
      const total = await k.query<{ n: string }>(
        fill(
          `/* pipeshub:oauth.app_count_owned */ SELECT count(*) AS n FROM oauth.apps WHERE @{M0}`,
          { M0: where },
        ),
        p.values,
      );
      const page = await k.query<AppRow>(
        fill(
          `/* pipeshub:oauth.app_list_owned */ SELECT @{M0} FROM oauth.apps WHERE @{M1} ORDER BY created_at DESC, id DESC LIMIT @{M2} OFFSET @{M3}`,
          { M0: COLS, M1: where, M2: p.add(q.limit), M3: p.add(q.skip) },
        ),
        p.values,
      );
      return {
        rows: page.rows.map(appDto),
        total: Number(total.rows[0]?.n ?? 0),
      };
    });
  }

  async updateOwned(
    orgId: string,
    userId: string,
    appId: string,
    patch: OAuthAppPatch,
    opts?: UpdateOwnedOptions,
  ): Promise<OAuthAppDto | null> {
    const id = oidOf(appId);
    const user = oidOf(userId);
    if (!id || !user) return null;
    const clean = stripNul(patch, 'oauth-app', 'patch') as Record<
      string,
      unknown
    >;
    return inOrgUnit(orgId, undefined, true, async (k) => {
      const lock = new Params();
      const p = new Params();
      const where = `${owned(p, k.orgId, user)} AND id = ${p.add(id)}`;
      const sets: string[] = [];
      let arrays = false;
      for (const [key, value] of Object.entries(clean)) {
        const col = PATCH[key];
        if (!col) throw new Error(`oauth app patch: unknown field ${key}`);
        arrays ||= col[1];
        sets.push(`${col[0]} = ${p.add(value === undefined ? null : value)}`);
      }
      // the row is locked first, so two replacements of an array queue instead of overwriting each other's revision
      const locked = await k.query(
        fill(
          `/* pipeshub:oauth.app_lock_owned */ SELECT 1 FROM oauth.apps WHERE @{M0} AND id = @{M1} FOR UPDATE`,
          { M0: owned(lock, k.orgId, user), M1: lock.add(id) },
        ),
        lock.values,
      );
      if (locked.rows.length === 0) return null;
      sets.push(`updated_at = ${p.add(new Date())}`);
      if (arrays) sets.push('version = version + 1');
      // saved only over the limit the caller read: the row is locked, so the comparison and the write cannot be split
      let stale =
        opts && 'overKnowledgeLimit' in opts
          ? ` AND knowledge_limit IS NOT DISTINCT FROM ${p.add(opts.overKnowledgeLimit === undefined || opts.overKnowledgeLimit === null ? null : JSON.stringify(opts.overKnowledgeLimit))}::jsonb`
          : '';
      if (opts?.overClientCredentials !== undefined) {
        stale += ` AND COALESCE('client_credentials' = ANY(allowed_grant_types), false) = ${p.add(opts.overClientCredentials)}::boolean`;
      }
      if (opts?.overAllowedScopes !== undefined) {
        stale += ` AND allowed_scopes = ${p.add(opts.overAllowedScopes)}::text[]`;
      }
      if (opts?.overAllowedGrantTypes !== undefined) {
        stale += ` AND allowed_grant_types = ${p.add(opts.overAllowedGrantTypes)}::text[]`;
      }
      if (opts?.overTokenIdentityUserId !== undefined) {
        stale += ` AND token_identity_user_id IS NOT DISTINCT FROM ${p.add(opts.overTokenIdentityUserId)}::text`;
      }
      if (opts?.overClientSecretEncrypted !== undefined) {
        stale += ` AND client_secret_encrypted = ${p.add(opts.overClientSecretEncrypted)}::text`;
      }
      const { rows } = await k.query<AppRow>(
        fill(
          `/* pipeshub:oauth.app_update_owned */ UPDATE oauth.apps SET @{M0} WHERE @{M1}@{M2} RETURNING @{M3}`,
          { M0: sets.join(', '), M1: where, M2: stale, M3: COLS },
        ),
        p.values,
      );
      if (rows[0]) return appDto(rows[0]);
      if (stale === '') return null;
      // a fresh parameter list: `lock` already holds the values of the lock query
      const reread = new Params();
      const now = await k.query<AppRow>(
        fill(
          `/* pipeshub:oauth.app_get_owned */ SELECT @{M0} FROM oauth.apps WHERE @{M1} AND id = @{M2}`,
          { M0: COLS, M1: owned(reread, k.orgId, user), M2: reread.add(id) },
        ),
        reread.values,
      );
      if (opts?.ignoreStale && now.rows[0]) return appDto(now.rows[0]);
      throw new ConflictError(
        'This application changed while you were editing it. Reload it and save again.',
      );
    });
  }

  /**
   * The app of a client id: in the ambient org, else in the install's organisation. Not found there, an instance client
   * (`isInstanceApp`: every organisation's) is read where instance clients are stored, and only an instance client.
   */
  private async byClient(
    clientId: string,
    cols: string,
    live: boolean,
    pick: (r: AppRow) => unknown,
  ): Promise<unknown> {
    if (!goodKey(clientId)) return null;
    const deleted = live ? ' AND NOT is_deleted' : '';
    const searched: { org?: string } = {};
    const own = await inKeyUnit<unknown>(
      () => clientOrg(clientId),
      false,
      null,
      async (k) => {
        searched.org = k.orgId;
        const { rows } = await k.query<AppRow>(
          fill(
            `/* pipeshub:oauth.app_by_client */ SELECT @{M0} FROM oauth.apps WHERE org_id = $1 AND client_id = $2@{M1} LIMIT 1`,
            { M0: cols, M1: deleted },
          ),
          [k.orgId, clientId],
        );
        return rows[0] ? pick(rows[0]) : null;
      },
    );
    if (own !== null) return own;
    const home = await instanceClientOrg();
    if (home === null || home === searched.org) return null;
    // The server names this organisation, not the caller: bound from whatever context the caller has, in a unit of its own.
    return outsideUnit(() =>
      forEnumeratedOrg(home, 'oauth.instance_client', () =>
        inOrgUnit(home, undefined, false, async (k) => {
          const { rows } = await k.query<AppRow>(
            fill(
              `/* pipeshub:oauth.app_by_instance_client */ SELECT @{M0} FROM oauth.apps WHERE org_id = $1 AND client_id = $2@{M1}
               AND (is_dynamic OR client_id = $3) LIMIT 1`,
              { M0: cols, M1: deleted },
            ),
            [k.orgId, clientId, FIRST_PARTY_DEVICE_CLIENT_ID],
          );
          return rows[0] ? pick(rows[0]) : null;
        }),
      ),
    );
  }

  findLiveByClientId(clientId: string): Promise<OAuthAppDto | null> {
    return this.byClient(
      clientId,
      COLS,
      true,
      appDto,
    ) as Promise<OAuthAppDto | null>;
  }

  findLiveAllowedScopes(clientId: string): Promise<{
    allowedScopes: string[];
    knowledgeLimit?: KnowledgeLimit;
    clientSecretEncrypted: string;
    tokenIdentityUserId?: string;
  } | null> {
    return this.byClient(
      clientId,
      'allowed_scopes, knowledge_limit, client_secret_encrypted, token_identity_user_id',
      true,
      (r) => ({
        allowedScopes: r.allowed_scopes,
        clientSecretEncrypted: r.client_secret_encrypted,
        ...(r.knowledge_limit !== null && {
          knowledgeLimit: r.knowledge_limit,
        }),
        ...(r.token_identity_user_id !== null && {
          tokenIdentityUserId: r.token_identity_user_id,
        }),
      }),
    ) as Promise<{
      allowedScopes: string[];
      knowledgeLimit?: KnowledgeLimit;
      clientSecretEncrypted: string;
      tokenIdentityUserId?: string;
    } | null>;
  }

  findLiveIdentity(
    clientId: string,
  ): Promise<{ createdBy: string; tokenIdentityUserId?: string } | null> {
    return this.byClient(
      clientId,
      'created_by, token_identity_user_id',
      true,
      (r) => ({
        createdBy: r.created_by,
        ...(r.token_identity_user_id !== null && {
          tokenIdentityUserId: r.token_identity_user_id,
        }),
      }),
    ) as Promise<{ createdBy: string; tokenIdentityUserId?: string } | null>;
  }

  findByClientId(clientId: string): Promise<OAuthAppDto | null> {
    return this.byClient(
      clientId,
      COLS,
      false,
      appDto,
    ) as Promise<OAuthAppDto | null>;
  }

  async addAllowedScopes(id: string, scopes: string[]): Promise<void> {
    const oid = oidOf(id);
    if (!oid || scopes.length === 0) return;
    const wanted = stripNul(scopes, 'oauth-app', 'scopes');
    await inUnit(undefined, { write: true }, async (k) => {
      await k.query(
        `/* pipeshub:oauth.app_add_scopes */ UPDATE oauth.apps SET allowed_scopes = allowed_scopes || ARRAY(
            SELECT u.s FROM unnest($3::text[]) WITH ORDINALITY AS u(s, o) WHERE u.s <> ALL(allowed_scopes) GROUP BY u.s ORDER BY min(u.o)),
            updated_at = $4 WHERE org_id = $1 AND id = $2::text`,
        [k.orgId, oid, wanted, new Date()],
      );
    });
  }

  async setDynamicGrant(
    orgId: string,
    id: string,
    grant: Pick<OAuthAppDto, 'allowedScopes' | 'allowedGrantTypes'>,
  ): Promise<void> {
    const appId = oidOf(id);
    if (appId === undefined) return;
    const scopes = stripNul(grant.allowedScopes, 'oauth-app', 'scopes');
    await inOrgUnit(orgId, undefined, true, async (k) => {
      await k.query(
        `/* pipeshub:oauth.app_set_dynamic_grant */ UPDATE oauth.apps SET allowed_scopes = $3, allowed_grant_types = $4, version = version + 1, updated_at = $5
            WHERE org_id = $1 AND id = $2::text AND is_dynamic AND NOT is_deleted`,
        [k.orgId, appId, scopes, grant.allowedGrantTypes, new Date()],
      );
    });
  }

  async disownInstanceApps(
    orgId: string,
    dynamicClientOrgId: string,
  ): Promise<number> {
    // Every row stays in its org here (row-level security, primary key (org_id, id)): nothing moves, and an app that would is refused.
    if (dynamicClientOrgId !== orgId) {
      const n = await inOrgUnit(orgId, undefined, false, async (k) => {
        const { rows } = await k.query<{ n: string }>(
          `/* pipeshub:oauth.app_instance_to_move */ SELECT count(*) AS n FROM oauth.apps
             WHERE org_id = $1 AND ((is_dynamic AND owner_format IS NULL) OR client_id = $2)`,
          [k.orgId, FIRST_PARTY_DEVICE_CLIENT_ID],
        );
        return Number(rows[0]?.n ?? 0);
      });
      if (n === 0) return 0;
      throw new Error(
        `Moving OAuth apps to another organisation is not supported on PostgreSQL (${String(n)} to move)`,
      );
    }
    return inOrgUnit(orgId, undefined, true, async (k) => {
      const { rowCount } = await k.query(
        `/* pipeshub:oauth.app_disown_instance */ UPDATE oauth.apps SET created_by = $2, owner_format = $5, version = version + 1, updated_at = $4
            WHERE org_id = $1 AND (is_dynamic OR client_id = $3) AND owner_format IS NULL`,
        [
          k.orgId,
          NO_APP_CREATOR,
          FIRST_PARTY_DEVICE_CLIENT_ID,
          new Date(),
          APP_OWNER_FORMAT,
        ],
      );
      return rowCount ?? 0;
    });
  }

  async listIngestClientIds(
    orgId: string,
    options?: { removed?: boolean },
  ): Promise<string[]> {
    return inOrgUnit(orgId, undefined, false, async (k) => {
      const { rows } = await k.query<{ client_id: string }>(
        `/* pipeshub:oauth.app_ingest_ids */ SELECT client_id FROM oauth.apps
           WHERE org_id = $1 AND ($3 OR NOT is_deleted) AND starts_with(client_id, $2)`,
        [k.orgId, INGEST_APP_CLIENT_ID_PREFIX, options?.removed === true],
      );
      return rows.map((r) => r.client_id);
    });
  }

  async softDeleteIngestClient(
    orgId: string,
    clientId: string,
    deletedBy: string | null,
    options?: { detach?: boolean },
  ): Promise<void> {
    if (
      !goodKey(clientId) ||
      !clientId.startsWith(INGEST_APP_CLIENT_ID_PREFIX)
    ) {
      return;
    }
    await inOrgUnit(orgId, undefined, true, async (k) => {
      await k.query(
        `/* pipeshub:oauth.app_delete_ingest */ UPDATE oauth.apps SET is_deleted = true, status = $3, deleted_by = $4, deleted_at = $5,
            client_secret_encrypted = '', version = version + 1, updated_at = $6,
            token_identity_user_id = CASE WHEN $7 THEN NULL ELSE token_identity_user_id END
            WHERE org_id = $1 AND client_id = $2 AND NOT is_deleted`,
        [
          k.orgId,
          clientId,
          OAuthAppStatus.REVOKED,
          deletedBy,
          Date.now(),
          new Date(),
          options?.detach === true,
        ],
      );
    });
  }

  async detachIngestClients(orgId: string, userId: string): Promise<void> {
    const id = oidOf(userId);
    if (!id) return;
    await inOrgUnit(orgId, undefined, true, async (k) => {
      await k.query(
        `/* pipeshub:oauth.app_detach_ingest */ UPDATE oauth.apps SET token_identity_user_id = NULL, version = version + 1, updated_at = $4
            WHERE org_id = $1 AND token_identity_user_id = $2 AND is_deleted AND starts_with(client_id, $3)`,
        [k.orgId, id, INGEST_APP_CLIENT_ID_PREFIX, new Date()],
      );
    });
  }

  async listClientIdsActingAs(userId: string): Promise<string[]> {
    const id = oidOf(userId);
    if (!id) return [];
    return inUnit(undefined, { write: false }, async (k) => {
      const { rows } = await k.query<{ client_id: string }>(
        `/* pipeshub:oauth.app_acting_as */ SELECT client_id FROM oauth.apps WHERE org_id = $1 AND token_identity_user_id = $2 AND NOT is_deleted ORDER BY created_at, id`,
        [k.orgId, id],
      );
      return rows.map((r) => r.client_id);
    });
  }

  async listClientIdsActingAsCreator(
    orgId: string,
    userId: string,
  ): Promise<string[]> {
    const id = oidOf(userId);
    if (!id) return [];
    return inOrgUnit(orgId, undefined, false, async (k) => {
      const { rows } = await k.query<{ client_id: string }>(
        fill(
          `/* pipeshub:oauth.app_acting_as_creator */ SELECT client_id FROM oauth.apps WHERE @{M0} ORDER BY created_at, id`,
          { M0: ACTING_AS_CREATOR },
        ),
        [k.orgId, id],
      );
      return rows.map((r) => r.client_id);
    });
  }

  async listClientCredentialsAppsCreatedBy(
    orgId: string,
    userId: string,
  ): Promise<Array<{ _id: string; clientId: string }>> {
    const user = oidOf(userId);
    if (!user) return [];
    return inOrgUnit(orgId, undefined, false, async (k) => {
      const p = new Params();
      const where = owned(p, k.orgId, user);
      const { rows } = await k.query<{ id: string; client_id: string }>(
        fill(
          `/* pipeshub:oauth.app_client_credentials_of_creator */ SELECT id, client_id FROM oauth.apps
             WHERE @{M0} AND 'client_credentials' = ANY(allowed_grant_types) ORDER BY created_at, id`,
          { M0: where },
        ),
        p.values,
      );
      return rows.map((r) => ({ _id: r.id, clientId: r.client_id }));
    });
  }

  async softDeleteActingAsCreator(
    orgId: string,
    userId: string,
    deletedBy: string | null,
  ): Promise<void> {
    const user = oidOf(userId);
    const by = deletedBy === null ? null : oidOf(deletedBy);
    if (!user || (deletedBy !== null && !by)) return;
    await inOrgUnit(orgId, undefined, true, (k) =>
      k.query(
        fill(
          `/* pipeshub:oauth.app_soft_delete_acting_as_creator */ UPDATE oauth.apps SET is_deleted = true, status = 'revoked', deleted_by = $3, updated_at = $4,
           deleted_at = $5, client_secret_encrypted = '' WHERE @{M0}`,
          { M0: ACTING_AS_CREATOR },
        ),
        [k.orgId, user, by, new Date(), Date.now()],
      ),
    );
  }

  listClientSecrets(
    orgId: string,
  ): Promise<Array<{ id: string; clientSecretEncrypted: string }>> {
    return inOrgUnit(orgId, undefined, false, async (k) => {
      const { rows } = await k.query<{
        id: string;
        client_secret_encrypted: string;
      }>(
        `/* pipeshub:oauth.app_client_secrets */ SELECT id, client_secret_encrypted FROM oauth.apps WHERE org_id = $1 AND client_secret_encrypted <> '' ORDER BY id`,
        [k.orgId],
      );
      return rows.map((r) => ({
        id: r.id,
        clientSecretEncrypted: r.client_secret_encrypted,
      }));
    });
  }

  async replaceClientSecret(
    orgId: string,
    id: string,
    expected: string,
    next: string,
  ): Promise<boolean> {
    const appId = oidOf(id);
    if (appId === undefined) return false;
    return inOrgUnit(orgId, undefined, true, async (k) => {
      const { rowCount } = await k.query(
        `/* pipeshub:oauth.app_replace_client_secret */ UPDATE oauth.apps SET client_secret_encrypted = $4
           WHERE org_id = $1 AND id = $2::text AND client_secret_encrypted = $3`,
        [k.orgId, appId, expected, next],
      );
      return rowCount === 1;
    });
  }

  async transferCreatedBy(
    orgId: string,
    fromUserId: string,
    toUserId: string,
  ): Promise<void> {
    const from = oidOf(fromUserId);
    const to = oidOf(toUserId);
    if (!from || !to) return;
    await inOrgUnit(orgId, undefined, true, (k) =>
      k.query(
        `/* pipeshub:oauth.app_transfer_created_by */ UPDATE oauth.apps SET created_by = $3, updated_at = $4
           WHERE org_id = $1 AND created_by = $2 AND NOT is_deleted`,
        [k.orgId, from, to, new Date()],
      ),
    );
  }

  async pageForRetention(
    orgId: string,
    q: { after?: string; limit: number },
  ): Promise<OAuthAppRetentionRow[]> {
    return inOrgUnit(orgId, undefined, false, async (k) => {
      const { rows } = await k.query<{
        id: string;
        client_id: string;
        is_deleted: boolean;
        is_dynamic: boolean;
        deleted_at: string | null;
        created_at: Date;
        updated_at: Date;
      }>(
        `/* pipeshub:oauth.app_page_for_retention */ SELECT id, client_id, is_deleted, is_dynamic, deleted_at, created_at, updated_at FROM oauth.apps
           WHERE org_id = $1 AND id > $2::text ORDER BY id LIMIT $3`,
        [k.orgId, q.after ?? '', q.limit],
      );
      return rows.map((r) => ({
        id: r.id,
        clientId: r.client_id,
        isDeleted: r.is_deleted,
        isDynamic: r.is_dynamic,
        ...(r.deleted_at !== null && { deletedAt: Number(r.deleted_at) }),
        createdAt: r.created_at,
        updatedAt: r.updated_at,
      }));
    });
  }

  async hardDelete(orgId: string, id: string): Promise<boolean> {
    const appId = oidOf(id);
    if (appId === undefined) return false;
    return inOrgUnit(orgId, undefined, true, async (k) => {
      const { rowCount } = await k.query(
        `/* pipeshub:oauth.app_hard_delete */ DELETE FROM oauth.apps WHERE org_id = $1 AND id = $2::text`,
        [k.orgId, appId],
      );
      return rowCount === 1;
    });
  }
}
