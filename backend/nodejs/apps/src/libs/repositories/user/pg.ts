/**
 * PostgreSQL implementation of the user repository (`DOC_STORE=postgres`). Every statement names the unit's organisation;
 * a call that carries an `orgId` must agree with it. Calls that name only an account id (a signed-in session, a token)
 * read the organisation the request is running as. An address is unique inside the organisation, removed accounts included.
 * The last-admin rule is serialised by locking the organisation row (`lockOrgAdminChanges`).
 */
import { markMembershipsEnded } from '../../utils/session-ended-marker';
import {
  assertReservedEmailDomainBelongsToServiceAccount,
  assertServiceAccountRole,
  serviceAccountAdminRoleError,
} from '../../../modules/user_management/constants/service-account.constants';
import { stripNul } from '../strip-nul';
import { escapeRegExp } from '../../../utils/escape-regexp';
import { ValidationError } from '../../errors/validation.error';
import {
  Params,
  assertOrg,
  fill,
  inUnit,
  likeEscape,
  newObjectId,
  oidOf,
  oidsOf,
  type KernelTx as PgKernelTx,
} from '../pg-util';
import { LAST_ACTIVE_ACTIVITIES } from '../../utils/userActivities.utils';
import { getIdentityPort } from '../identity';
import { nextSlug } from '../slug/pg';
import type { Tx } from '../uow';
import type {
  DirectoryQuery,
  MemberSummaryDto,
  UserAccountState,
  UserAuthSnapshot,
  UserDto,
  HeirProjectRole,
  UserPurgeState,
  UserFields,
  UserRepository,
  UserRole,
  UserRoleSnapshot,
  UserWithGroupsDto,
} from './types';
import { kernelTx } from '../pg';
import type { Importable, ImportStats, NeutralDoc } from '../import';
import { importUserDocs } from './pg-import';
import { noteUsedAddresses, usedAddressesAmong } from '../used-address/pg';
import { BLANKS, normalisedAddress } from '../used-address/types';
import {
  HOLD_FULL,
  HOLD_UNCHECKED,
  type AccountToClose,
  type ChangedAccount,
  AddressHolder,
  holdAfterAddressChange,
} from './push-hold';

interface UserRow {
  id: string;
  org_id: string;
  slug: string;
  full_name: string | null;
  first_name: string | null;
  last_name: string | null;
  middle_name: string | null;
  email: string;
  mobile: string | null;
  has_logged_in: boolean;
  designation: string | null;
  kind: 'human' | 'service';
  description: string | null;
  is_disabled: boolean;
  restore_op_id: string | null;
  role: UserRole;
  address: Record<string, unknown> | null;
  is_deleted: boolean;
  deleted_by: string | null;
  deleted_at: Date | null;
  purge: UserPurgeState | null;
  version: number;
  created_at: Date;
  updated_at: Date;
}

const COLS = `u.id, u.org_id, u.slug, u.full_name, u.first_name, u.last_name, u.middle_name, u.email, u.mobile, u.has_logged_in, u.designation, u.kind,
  u.description, u.is_disabled, u.restore_op_id, u.role, u.address, u.is_deleted, u.deleted_by, u.deleted_at, u.purge, u.version, u.created_at, u.updated_at`;

function dto(r: UserRow): UserDto {
  const o = withOpenRestore(r);
  // An open restore is for `withOpenRestore` only: these rows are also what the API answers.
  if (o.purge && !o.isDeleted) delete o.purge;
  return o;
}

function withOpenRestore(r: UserRow): UserDto {
  const o: Record<string, unknown> = {
    _id: r.id,
    orgId: r.org_id,
    slug: r.slug,
    email: r.email,
    hasLoggedIn: r.has_logged_in,
    kind: r.kind,
    isDisabled: r.is_disabled,
    role: r.role,
    isDeleted: r.is_deleted,
    createdAt: r.created_at,
    updatedAt: r.updated_at,
    __v: r.version,
  };
  if (r.full_name !== null) o.fullName = r.full_name;
  if (r.first_name !== null) o.firstName = r.first_name;
  if (r.last_name !== null) o.lastName = r.last_name;
  if (r.middle_name !== null) o.middleName = r.middle_name;
  if (r.mobile !== null) o.mobile = r.mobile;
  if (r.designation !== null) o.designation = r.designation;
  if (r.description !== null) o.description = r.description;
  if (r.restore_op_id !== null) o.restoreOpId = r.restore_op_id;
  if (r.address !== null) o.address = r.address;
  if (r.deleted_by !== null) o.deletedBy = r.deleted_by;
  if (r.deleted_at) o.deletedAt = r.deleted_at;
  if (r.purge) o.purge = r.purge;
  return o as unknown as UserDto;
}

/** `_id` always, then the named fields that are set (a selection of fields leaves out what is not stored). */
function pick<K extends keyof UserDto>(
  r: UserRow,
  fields: K[],
): Pick<UserDto, K> {
  const full = dto(r) as unknown as Record<string, unknown>;
  const out: Record<string, unknown> = { _id: full._id };
  for (const f of fields)
    if (full[f as string] !== undefined) out[f as string] = full[f as string];
  return out as unknown as Pick<UserDto, K>;
}

/** Fields a caller may write and the column each lands in; the document schema trimmed these strings. */
const TRIMMED = new Set([
  'fullName',
  'firstName',
  'lastName',
  'middleName',
  'designation',
  'description',
]);
const COLUMNS: Record<string, string> = {
  fullName: 'full_name',
  firstName: 'first_name',
  lastName: 'last_name',
  middleName: 'middle_name',
  email: 'email',
  mobile: 'mobile',
  hasLoggedIn: 'has_logged_in',
  designation: 'designation',
  role: 'role',
  address: 'address',
  kind: 'kind',
  description: 'description',
  isDisabled: 'is_disabled',
  isDeleted: 'is_deleted',
};
const NOT_NULL = new Set([
  'email',
  'hasLoggedIn',
  'role',
  'kind',
  'isDisabled',
  'isDeleted',
]);

function value(field: string, v: unknown): unknown {
  if (v === undefined || v === null) return null;
  if (field === 'address') return JSON.stringify(v);
  if (typeof v === 'string') {
    const s = stripNul(v, 'user', field);
    if (field === 'email') return s.toLowerCase();
    return TRIMMED.has(field) ? s.trim() : s;
  }
  return v;
}

/** The writable fields present in `fields`, with their column values (a field present and `undefined` clears the column). */
function writable(fields: UserFields): Array<[string, string, unknown]> {
  const out: Array<[string, string, unknown]> = [];
  for (const [f, col] of Object.entries(COLUMNS)) {
    if (!Object.prototype.hasOwnProperty.call(fields, f)) continue;
    const v = value(f, fields[f]);
    if (v === null && NOT_NULL.has(f)) continue;
    out.push([f, col, v]);
  }
  return out;
}

const rule = (kind: unknown, role: unknown, email: unknown): void => {
  assertServiceAccountRole(
    typeof kind === 'string' ? kind : undefined,
    typeof role === 'string' ? role : undefined,
  );
  assertReservedEmailDomainBelongsToServiceAccount(
    typeof kind === 'string' ? kind : undefined,
    typeof email === 'string' ? email : undefined,
  );
};

/** What a removal writes. The account that a removal made full already keeps its life: it is the same removal. */
const REMOVAL_HOLD = `push_hold = CASE WHEN u.kind = 'service' THEN u.push_hold ELSE 'full' END,
  push_life = CASE WHEN u.kind = 'service' OR (u.is_deleted AND u.push_hold = 'full' AND u.push_life IS NOT NULL) THEN u.push_life ELSE gen_random_uuid()::text END`;

/** Those of the addresses that a removed account still has. */
async function removedWith(
  k: PgKernelTx,
  addresses: string[],
): Promise<string[]> {
  const { rows } = await k.query<{ email: string }>(
    `/* pipeshub:identity.user_given_up */ SELECT u.email FROM identity.users u WHERE u.org_id = $1 AND u.email = ANY($2::text[]) AND u.is_deleted AND u.kind <> 'service'
      UNION ALL SELECT u.email FROM identity.users u WHERE u.org_id = $1 AND u.email <> btrim(u.email, $3) AND btrim(u.email, $3) = ANY($2::text[]) AND u.is_deleted AND u.kind <> 'service'`,
    [k.orgId, addresses.map(normalisedAddress), BLANKS],
  );
  return rows.map((r) => normalisedAddress(r.email));
}

/** Looks up the addresses of accounts whose hold is `unchecked`. A statement of its own, after the write: it sees what committed while that waited. */
async function settleHolds(k: PgKernelTx, ids: string[]): Promise<void> {
  const { rows } = await k.query<{ id: string; email: string }>(
    '/* pipeshub:identity.user_unchecked */ SELECT u.id, u.email FROM identity.users u WHERE u.org_id = $1 AND u.id = ANY($2::text[]) AND u.push_hold = $3 AND NOT u.is_deleted AND NOT u.is_disabled ORDER BY u.id FOR UPDATE',
    [k.orgId, ids, HOLD_UNCHECKED],
  );
  if (rows.length === 0) return;
  const asked = rows.map((r) => r.email);
  const used = new Set([
    ...(await usedAddressesAmong(k, asked)),
    ...(await removedWith(k, asked)),
  ]);
  await k.query(
    '/* pipeshub:identity.user_settle_hold */ UPDATE identity.users u SET push_hold = CASE WHEN u.id = ANY($3::text[]) THEN $4 END WHERE u.org_id = $1 AND u.id = ANY($2::text[])',
    [
      k.orgId,
      rows.map((r) => r.id),
      rows.filter((r) => used.has(normalisedAddress(r.email))).map((r) => r.id),
      HOLD_FULL,
    ],
  );
}

/** Before the address of a locked account changes: remembers it and answers the hold the change leaves. */
async function holdForMove(k: PgKernelTx, row: UserRow): Promise<string> {
  await noteUsedAddresses(k, [row.email]);
  const { rows } = await k.query<{ push_hold: string | null }>(
    '/* pipeshub:identity.user_hold */ SELECT u.push_hold FROM identity.users u WHERE u.org_id = $1 AND u.id = $2::text',
    [k.orgId, row.id],
  );
  return holdAfterAddressChange(rows[0]?.push_hold);
}

/** The caller looks the address up (`settleHolds`) once all its accounts are written. */
async function insertUser(
  k: PgKernelTx,
  fields: UserFields,
  now: Date,
): Promise<UserDto> {
  const cols = writable(fields);
  const has = (f: string): unknown => cols.find(([name]) => name === f)?.[2];
  const email = has('email');
  if (typeof email !== 'string' || email === '')
    throw new ValidationError('Email required', []);
  rule(has('kind') ?? 'human', has('role') ?? 'member', email);
  const slug = await nextSlug(k, 'User');
  const person = (has('kind') ?? 'human') !== 'service';
  const id = newObjectId();
  const names = [
    'org_id',
    'id',
    'slug',
    'push_hold',
    'created_at',
    'updated_at',
    ...cols.map(([, c]) => c),
  ];
  const values = [
    k.orgId,
    id,
    slug,
    person ? HOLD_UNCHECKED : null,
    now,
    now,
    ...cols.map(([, , v]) => v),
  ];
  const marks = names.map(
    (n, i) => `$${String(i + 1)}${n === 'address' ? '::jsonb' : ''}`,
  );
  const { rows } = await k.query<UserRow>(
    fill(
      '/* pipeshub:identity.user_create */ INSERT INTO identity.users AS u (@{NAMES}) VALUES (@{MARKS}) RETURNING @{COLS}',
      { NAMES: names.join(', '), MARKS: marks.join(', '), COLS },
    ),
    values,
  );
  return dto(rows[0] as UserRow);
}

/** Who the people picker may offer: never another org's, removed, disabled or service users. */
const ACTIVE_MEMBER =
  "u.org_id = $1 AND NOT u.is_deleted AND NOT u.is_disabled AND u.kind = 'human'";

function search(p: Params, text: string): string {
  const pattern = `%${likeEscape(text)}%`;
  const ref = p.add(pattern);
  return `(u.full_name ILIKE ${ref} ESCAPE '\\' OR u.email ILIKE ${ref} ESCAPE '\\')`;
}

export class PgUserRepository implements UserRepository, Importable {
  /** The migration copy: see ./pg-import. */
  importBatch(
    collection: string,
    docs: NeutralDoc[],
    tx: Tx,
  ): Promise<ImportStats> {
    return importUserDocs(kernelTx(tx), collection, docs);
  }
  private one(
    sql: string,
    params: unknown[],
    orgId: string | undefined,
  ): Promise<UserDto | null> {
    return inUnit(undefined, { write: false }, async (k) => {
      if (orgId !== undefined) assertOrg(k, orgId);
      const { rows } = await k.query<UserRow>(fill(sql, { COLS }), [
        k.orgId,
        ...params,
      ]);
      return rows[0] ? dto(rows[0]) : null;
    });
  }

  private async rowsOf(
    sql: string,
    orgId: string | undefined,
    params: unknown[],
  ): Promise<UserRow[]> {
    return inUnit(undefined, { write: false }, async (k) => {
      if (orgId !== undefined) assertOrg(k, orgId);
      const { rows } = await k.query<UserRow>(fill(sql, { COLS }), [
        k.orgId,
        ...params,
      ]);
      return rows;
    });
  }

  // ---- single account
  async getLive(orgId: string, id: string): Promise<UserDto | null> {
    const oid = oidOf(id);
    return oid === undefined
      ? null
      : this.one(
          '/* pipeshub:identity.user_get_live */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND u.id = $2::text AND NOT u.is_deleted LIMIT 1',
          [oid],
          orgId,
        );
  }

  async getForEdit(orgId: string, id: string): Promise<UserDto | null> {
    const user = await this.getAny(orgId, id);
    return user?.isDeleted ? null : user;
  }

  async getEmail(
    orgId: string,
    id: string,
  ): Promise<Pick<UserDto, 'email'> | null> {
    const u = await this.getLive(orgId, id);
    const out: Pick<UserDto, 'email'> & { _id: string } = {
      _id: u?._id ?? '',
      email: u?.email ?? '',
    };
    return u ? out : null;
  }

  async getAny(orgId: string, id: string): Promise<UserDto | null> {
    const oid = oidOf(id);
    if (oid === undefined) return null;
    const [row] = await this.rowsOf(
      '/* pipeshub:identity.user_get_any */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND u.id = $2::text LIMIT 1',
      orgId,
      [oid],
    );
    return row ? withOpenRestore(row) : null;
  }

  async getLiveById(id: string): Promise<UserDto | null> {
    const oid = oidOf(id);
    return oid === undefined
      ? null
      : this.one(
          '/* pipeshub:identity.user_get_live_by_id */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND u.id = $2::text AND NOT u.is_deleted LIMIT 1',
          [oid],
          undefined,
        );
  }

  async getAccountState(id: string): Promise<UserAccountState | null> {
    const u = await this.getLiveById(id);
    return u ? { kind: u.kind, role: u.role, isDisabled: u.isDisabled } : null;
  }

  async getAuthSnapshot(
    orgId: string,
    id: string,
  ): Promise<UserAuthSnapshot | null> {
    const u = await this.getLive(orgId, id);
    if (!u) return null;
    return {
      _id: u._id,
      email: u.email,
      ...(u.fullName !== undefined && { fullName: u.fullName }),
      role: u.role,
      isDisabled: u.isDisabled,
      kind: u.kind,
    };
  }

  async getRoleSnapshot(
    orgId: string,
    id: string,
  ): Promise<UserRoleSnapshot | null> {
    const u = await this.getLive(orgId, id);
    return u ? { role: u.role, kind: u.kind } : null;
  }

  async getByEmail(email: string): Promise<UserDto | null> {
    return this.one(
      '/* pipeshub:identity.user_get_by_email */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND u.email = $2 LIMIT 1',
      [stripNul(email, 'user', 'email').toLowerCase()],
      undefined,
    );
  }

  async getLiveFields<K extends keyof UserDto>(
    orgId: string,
    id: string,
    fields: K[],
    opts: { serviceOnly?: boolean; strict?: boolean } = {},
  ): Promise<Pick<UserDto, K> | null> {
    const oid = oidOf(id);
    if (oid === undefined) return null;
    const rows = await this.rowsOf(
      opts.serviceOnly
        ? "/* pipeshub:identity.user_live_service_fields */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND u.id = $2::text AND NOT u.is_deleted AND u.kind = 'service' ORDER BY u.id"
        : '/* pipeshub:identity.user_live_fields */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND u.id = $2::text AND NOT u.is_deleted ORDER BY u.id',
      orgId,
      [oid],
    );
    return rows[0] ? pick(rows[0], fields) : null;
  }

  async getByIdOrEmail<K extends keyof UserDto>(
    orgId: string,
    key: { id: string } | { email: string },
    fields: K[],
  ): Promise<Pick<UserDto, K> | null> {
    let rows: UserRow[];
    if ('id' in key) {
      const oid = oidOf(key.id);
      if (oid === undefined) return null;
      rows = await this.rowsOf(
        '/* pipeshub:identity.user_by_id_any */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND u.id = $2::text ORDER BY u.id',
        orgId,
        [oid],
      );
    } else {
      rows = await this.rowsOf(
        '/* pipeshub:identity.user_by_email_any */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND u.email = $2 ORDER BY u.id',
        orgId,
        [stripNul(key.email, 'user', 'email').toLowerCase()],
      );
    }
    return rows[0] ? pick(rows[0], fields) : null;
  }

  async listFieldsByIds<K extends keyof UserDto>(
    ids: string[],
    fields: K[],
  ): Promise<Array<Pick<UserDto, K>>> {
    const list = oidsOf(ids);
    if (list.length === 0) return [];
    const rows = await this.rowsOf(
      '/* pipeshub:identity.user_fields_by_ids */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND u.id = ANY($2::text[]) ORDER BY u.id',
      undefined,
      [list],
    );
    return rows.map((r) => pick(r, fields));
  }

  async getOldestId(orgId: string): Promise<string | null> {
    const rows = await this.rowsOf(
      '/* pipeshub:identity.user_oldest */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND NOT u.is_deleted ORDER BY u.created_at, u.id LIMIT 1',
      orgId,
      [],
    );
    return rows[0]?.id ?? null;
  }

  async getAnyById(id: string): Promise<UserDto | null> {
    const oid = oidOf(id);
    return oid === undefined
      ? null
      : this.one(
          '/* pipeshub:identity.user_get_any_by_id */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND u.id = $2::text LIMIT 1',
          [oid],
          undefined,
        );
  }

  async getLiveByEmail(orgId: string, email: string): Promise<UserDto | null> {
    return this.one(
      '/* pipeshub:identity.user_get_live_by_email */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND u.email = $2 AND NOT u.is_deleted LIMIT 1',
      [stripNul(email, 'user', 'email').toLowerCase()],
      orgId,
    );
  }

  async getContact(
    id: string,
  ): Promise<Pick<UserDto, '_id' | 'fullName' | 'email'> | null> {
    const u = await this.getAnyById(id);
    if (!u) return null;
    return {
      _id: u._id,
      email: u.email,
      ...(u.fullName !== undefined && { fullName: u.fullName }),
    };
  }

  // ---- lists
  async listLiveByIds(orgId: string, ids: string[]): Promise<UserDto[]> {
    const list = oidsOf(ids);
    return list.length === 0
      ? []
      : (
          await this.rowsOf(
            '/* pipeshub:identity.user_list_live_by_ids */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND NOT u.is_deleted AND u.id = ANY($2::text[]) ORDER BY u.id',
            orgId,
            [list],
          )
        ).map(dto);
  }

  async listNamesByIds(
    orgId: string,
    ids: string[],
  ): Promise<MemberSummaryDto[]> {
    const list = oidsOf(ids);
    if (list.length === 0) return [];
    return (
      await this.rowsOf(
        '/* pipeshub:identity.user_list_names */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND NOT u.is_deleted AND u.id = ANY($2::text[]) ORDER BY u.id',
        orgId,
        [list],
      )
    ).map((r) => summary(r));
  }

  async searchActiveMembers(
    orgId: string,
    tokens: string[],
    q: { tier: 0 | 1 | 2; excludeIds: string[]; limit: number },
  ): Promise<UserDto[]> {
    if (tokens.length === 0 || q.limit <= 0) return [];
    const p = new Params();
    p.add(null); // $1 is the unit's org, prepended by rowsOf
    const starts = (col: string, ref: string): string =>
      `${col} ILIKE ${ref}::text || '%' ESCAPE '\\'`;
    const word = (ref: string): string =>
      `u.full_name ~* ('(^|\\s)' || ${ref}::text)`;
    const refs = tokens.map((t) => ({
      like: p.add(likeEscape(t)),
      re: p.add(escapeRegExp(t)),
    }));
    const conds = refs.map(
      ({ like, re }) =>
        `(${['u.first_name', 'u.middle_name', 'u.last_name', 'u.email'].map((c) => starts(c, like)).join(' OR ')} OR ${word(re)})`,
    );
    const { like: like0, re: re0 } = refs[0] as { like: string; re: string };
    const tier = [
      `(${starts('u.first_name', like0)} OR ${starts('u.full_name', like0)})`,
      `(${starts('u.middle_name', like0)} OR ${starts('u.last_name', like0)} OR u.full_name ~* ('\\s' || ${re0}::text))`,
      'TRUE',
    ][q.tier];
    const exclude = p.add(oidsOf(q.excludeIds));
    const limit = p.add(q.limit);
    const rows = await this.rowsOf(
      `/* pipeshub:identity.user_search_active_members */ SELECT @{COLS} FROM identity.users u WHERE ${ACTIVE_MEMBER}
        AND ${conds.join(' AND ')} AND ${tier} AND NOT (u.id = ANY(${exclude}::text[]))
        ORDER BY u.full_name COLLATE "C" NULLS FIRST, u.id LIMIT ${limit}`,
      orgId,
      p.values.slice(1),
    );
    return rows.map(dto);
  }

  async listNamedActiveMembers(
    orgId: string,
    limit: number,
    excludeIds: string[],
  ): Promise<UserDto[]> {
    if (limit <= 0) return [];
    const rows = await this.rowsOf(
      `/* pipeshub:identity.user_list_named_active_members */ SELECT @{COLS} FROM identity.users u WHERE ${ACTIVE_MEMBER}
        AND u.has_logged_in AND u.full_name > '' AND NOT (u.id = ANY($2::text[]))
        ORDER BY u.full_name COLLATE "C", u.id LIMIT $3`,
      orgId,
      [oidsOf(excludeIds), limit],
    );
    return rows.map(dto);
  }

  async listAllLive(orgId: string): Promise<UserDto[]> {
    return (
      await this.rowsOf(
        '/* pipeshub:identity.user_list_all_live */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND NOT u.is_deleted ORDER BY u.id',
        orgId,
        [],
      )
    ).map(dto);
  }

  async listIdsInOrg(orgId: string): Promise<string[]> {
    return (
      await this.rowsOf(
        '/* pipeshub:identity.user_list_ids_in_org */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 ORDER BY u.id',
        orgId,
        [],
      )
    ).map((r) => dto(r)._id);
  }

  async listSummariesByIds(
    orgId: string,
    ids: string[],
  ): Promise<
    Array<Pick<UserDto, '_id' | 'hasLoggedIn' | 'fullName' | 'role'>>
  > {
    const list = oidsOf(ids);
    if (list.length === 0) return [];
    const rows = await this.rowsOf(
      '/* pipeshub:identity.user_list_summaries */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND u.id = ANY($2::text[]) ORDER BY u.id',
      orgId,
      [list],
    );
    return rows.map(
      (r) =>
        pick(r, ['hasLoggedIn', 'fullName', 'role'] as Array<
          'hasLoggedIn' | 'fullName' | 'role'
        >) as Pick<UserDto, '_id' | 'hasLoggedIn' | 'fullName' | 'role'>,
    );
  }

  async listDirectory(
    orgId: string,
    q: DirectoryQuery,
  ): Promise<{ rows: UserDto[]; total: number }> {
    const blockedIds =
      q.blocked !== undefined
        ? await getIdentityPort().blockedUserIds(orgId)
        : undefined;
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const p = new Params();
      const org = p.add(k.orgId);
      const conds = [`u.org_id = ${org}`, 'NOT u.is_deleted'];
      if (!q.includeServiceAccounts) conds.push("u.kind <> 'service'");
      if (q.search !== undefined && q.search !== '')
        conds.push(search(p, q.search));
      const loggedIn =
        q.hasLoggedIn !== undefined
          ? `u.has_logged_in = ${p.add(q.hasLoggedIn)}`
          : undefined;
      let status = loggedIn;
      if (blockedIds !== undefined) {
        const isBlocked = `u.id = ANY(${p.add(oidsOf(blockedIds))}::text[])`;
        if (q.blocked === true) {
          // blocked people, and with `hasLoggedIn` either condition
          status = loggedIn ? `(${loggedIn} OR ${isBlocked})` : isBlocked;
        } else {
          status = `${loggedIn ? `${loggedIn} AND ` : ''}NOT (${isBlocked})`;
        }
      }
      if (q.disabled === true) {
        status = status ? `((${status}) OR u.is_disabled)` : 'u.is_disabled';
      } else if (q.disabled === false) conds.push('NOT u.is_disabled');
      if (status) conds.push(status);
      if (q.groupIds !== undefined && q.groupIds.length > 0) {
        conds.push(`u.id IN (SELECT m.user_id FROM identity.user_group_members m JOIN identity.user_groups g ON g.org_id = m.org_id AND g.id = m.group_id
          WHERE m.org_id = ${org} AND g.org_id = ${org} AND NOT g.is_deleted AND g.id = ANY(${p.add(oidsOf(q.groupIds))}::text[]))`);
      }
      if (q.createdAt?.from !== undefined)
        conds.push(`u.created_at >= ${p.add(q.createdAt.from)}`);
      if (q.createdAt?.to !== undefined)
        conds.push(`u.created_at < ${p.add(q.createdAt.to)}`);
      const { from, to } = q.lastActive ?? {};
      if (from !== undefined || to !== undefined) {
        const types = p.add([...LAST_ACTIVE_ACTIVITIES]);
        // By the index user_activities_by_user, one short look per person and bound.
        const active = (since?: Date): string =>
          `EXISTS (SELECT 1 FROM identity.user_activities a WHERE a.org_id = ${org} AND a.user_id = u.id AND NOT a.is_deleted
            AND a.activity_type = ANY(${types}::text[])${since === undefined ? '' : ` AND a.created_at >= ${p.add(since)}`})`;
        conds.push(active(from));
        if (to !== undefined) conds.push(`NOT ${active(to)}`);
      }
      const where = conds.join(' AND ');
      const page = await k.query<UserRow>(
        `/* pipeshub:identity.user_directory */ SELECT ${COLS} FROM identity.users u WHERE ${where}
          ORDER BY u.full_name COLLATE "C" ASC NULLS FIRST, u.id LIMIT ${p.add(q.limit)} OFFSET ${p.add(q.skip)}`,
        p.values,
      );
      const count = await k.query<{ n: string }>(
        `/* pipeshub:identity.user_directory_count */ SELECT count(*) AS n FROM identity.users u WHERE ${where}`,
        p.values.slice(0, p.values.length - 2),
      );
      return { rows: page.rows.map(dto), total: Number(count.rows[0]?.n ?? 0) };
    });
  }

  async listWithGroups(
    orgId: string,
    opts: { includeServiceAccounts?: boolean } = {},
  ): Promise<UserWithGroupsDto[]> {
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{
        id: string;
        full_name: string | null;
        has_logged_in: boolean;
        groups: Array<{ name: string; type: string }>;
      }>(
        `/* pipeshub:identity.user_list_with_groups */ SELECT u.id, u.full_name, u.has_logged_in,
            COALESCE((SELECT jsonb_agg(jsonb_build_object('name', g.name, 'type', g.type) ORDER BY g.id)
                        FROM identity.user_group_members m JOIN identity.user_groups g ON g.org_id = m.org_id AND g.id = m.group_id
                       WHERE m.org_id = $1 AND g.org_id = $1 AND m.user_id = u.id AND NOT g.is_deleted), '[]'::jsonb) AS groups
           FROM identity.users u WHERE u.org_id = $1 AND NOT u.is_deleted AND ($2::boolean OR u.kind <> 'service') ORDER BY u.id`,
        [k.orgId, opts.includeServiceAccounts === true],
      );
      return rows.map((r) => ({
        _id: r.id,
        orgId: k.orgId,
        ...(r.full_name !== null && { fullName: r.full_name }),
        hasLoggedIn: r.has_logged_in,
        groups: r.groups,
      }));
    });
  }

  async listMembersPage(
    orgId: string,
    ids: string[],
    q: {
      search?: string;
      skip: number;
      limit: number;
      includeServiceAccounts?: boolean;
    },
  ): Promise<{ rows: MemberSummaryDto[]; total: number }> {
    const list = oidsOf(ids);
    if (list.length === 0) return { rows: [], total: 0 };
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const p = new Params();
      const conds = [
        `u.org_id = ${p.add(k.orgId)}`,
        'NOT u.is_deleted',
        `u.id = ANY(${p.add(list)}::text[])`,
      ];
      if (q.includeServiceAccounts !== true) conds.push("u.kind <> 'service'");
      if (q.search !== undefined && q.search !== '')
        conds.push(search(p, q.search));
      const where = conds.join(' AND ');
      const count = await k.query<{ n: string }>(
        `/* pipeshub:identity.user_members_count */ SELECT count(*) AS n FROM identity.users u WHERE ${where}`,
        p.values,
      );
      const page = await k.query<UserRow>(
        `/* pipeshub:identity.user_members_page */ SELECT ${COLS} FROM identity.users u WHERE ${where} ORDER BY u.id LIMIT ${p.add(q.limit)} OFFSET ${p.add(q.skip)}`,
        p.values,
      );
      return {
        rows: page.rows.map((r) => summary(r)),
        total: Number(count.rows[0]?.n ?? 0),
      };
    });
  }

  async listByEmails(orgId: string, emails: string[]): Promise<UserDto[]> {
    if (emails.length === 0) return [];
    return (
      await this.rowsOf(
        '/* pipeshub:identity.user_list_by_emails */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND u.email = ANY($2::text[]) ORDER BY u.id',
        orgId,
        [emails.map((e) => stripNul(e, 'user', 'email').toLowerCase())],
      )
    ).map(withOpenRestore);
  }

  async listAdminIds(orgId: string): Promise<string[]> {
    return (
      await this.rowsOf(
        "/* pipeshub:identity.user_list_admin_ids */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND u.role = 'admin' AND NOT u.is_deleted AND u.kind <> 'service' ORDER BY u.id",
        orgId,
        [],
      )
    ).map((r) => r.id);
  }

  async listServiceAccounts(orgId: string): Promise<UserDto[]> {
    return (
      await this.rowsOf(
        "/* pipeshub:identity.user_list_service */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND u.kind = 'service' AND NOT u.is_deleted ORDER BY u.created_at DESC, u.id DESC",
        orgId,
        [],
      )
    ).map(dto);
  }

  async serviceAccountIdsAmong(
    orgId: string,
    ids: string[],
  ): Promise<string[]> {
    const list = oidsOf(ids);
    if (list.length === 0) return [];
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{ id: string }>(
        "/* pipeshub:identity.user_service_among */ SELECT u.id FROM identity.users u WHERE u.org_id = $1 AND u.id = ANY($2::text[]) AND u.kind = 'service' ORDER BY u.id",
        [k.orgId, list],
      );
      return rows.map((r) => r.id);
    });
  }

  async getServiceAccount(orgId: string, id: string): Promise<UserDto | null> {
    const oid = oidOf(id);
    return oid === undefined
      ? null
      : this.one(
          "/* pipeshub:identity.user_get_service */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND u.id = $2::text AND u.kind = 'service' AND NOT u.is_deleted LIMIT 1",
          [oid],
          orgId,
        );
  }

  async countActiveAdmins(orgId: string, tx?: Tx): Promise<number> {
    return inUnit(tx, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{ n: string }>(
        "/* pipeshub:identity.user_count_admins */ SELECT count(*) AS n FROM identity.users u WHERE u.org_id = $1 AND u.role = 'admin' AND NOT u.is_deleted AND u.kind <> 'service'",
        [k.orgId],
      );
      return Number(rows[0]?.n ?? 0);
    });
  }

  async countLive(
    orgId: string,
    withServiceAccounts: boolean,
  ): Promise<number> {
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{ n: string }>(
        "/* pipeshub:identity.user_count_live */ SELECT count(*) AS n FROM identity.users u WHERE u.org_id = $1 AND NOT u.is_deleted AND ($2 OR u.kind <> 'service')",
        [k.orgId, withServiceAccounts],
      );
      return Number(rows[0]?.n ?? 0);
    });
  }

  // ---- address checks
  async existsLiveEmail(email: string): Promise<boolean> {
    return (await this.getLiveByEmailAmbient(email)) !== null;
  }

  private getLiveByEmailAmbient(email: string): Promise<UserDto | null> {
    return this.one(
      '/* pipeshub:identity.user_exists_live_email */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND u.email = $2 AND NOT u.is_deleted LIMIT 1',
      [stripNul(email, 'user', 'email').toLowerCase()],
      undefined,
    );
  }

  async emailTakenByOther(
    orgId: string,
    email: string,
    exceptId: string,
  ): Promise<boolean> {
    const rows = await this.rowsOf(
      '/* pipeshub:identity.user_email_taken_by_other */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND u.email = $2 AND u.id <> $3::text AND NOT u.is_deleted ORDER BY u.id',
      orgId,
      [stripNul(email, 'user', 'email').toLowerCase(), oidOf(exceptId) ?? ''],
    );
    return rows.length > 0;
  }

  async emailTakenElsewhere(email: string, exceptId: string): Promise<boolean> {
    const address = stripNul(email, 'user', 'email').toLowerCase();
    // in this organisation, removed accounts included (the install has one)
    const here = await this.rowsOf(
      '/* pipeshub:identity.user_email_taken_elsewhere */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND u.email = $2 AND u.id <> $3::text ORDER BY u.id',
      undefined,
      [address, oidOf(exceptId) ?? ''],
    );
    return here.length > 0;
  }

  async listSignInEligible(
    orgId: string,
  ): Promise<Array<Pick<UserDto, '_id' | 'fullName' | 'email'>>> {
    const rows = await this.rowsOf(
      `/* pipeshub:identity.user_sign_in_eligible */ SELECT @{COLS} FROM identity.users u
        WHERE u.org_id = $1 AND NOT u.is_deleted AND u.has_logged_in AND NOT u.is_disabled AND u.kind <> 'service' ORDER BY u.id`,
      orgId,
      [],
    );
    return rows.map((r) => pick(r, ['_id', 'fullName', 'email']));
  }

  async listLiveByEmail<K extends keyof UserDto>(
    email: string,
    fields: K[],
    orgId?: string,
  ): Promise<Array<Pick<UserDto, K>>> {
    const rows = await this.rowsOf(
      '/* pipeshub:identity.user_live_by_email */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND u.email = $2 AND NOT u.is_deleted ORDER BY u.id',
      orgId,
      [stripNul(email, 'user', 'email').toLowerCase()],
    );
    return rows.map((r) => pick(r, fields));
  }

  async findActiveByEmail(
    email: string,
  ): Promise<{ _id: string; orgId: string; email: string } | null> {
    const rows = await this.rowsOf(
      '/* pipeshub:identity.user_active_by_email */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND u.email = $2 AND NOT u.is_deleted ORDER BY u.id LIMIT 1',
      undefined,
      [stripNul(email, 'user', 'email').toLowerCase()],
    );
    const r = rows[0];
    return r ? { _id: r.id, orgId: r.org_id, email: r.email } : null;
  }

  async listLiveMembershipsByEmail(
    email: string,
  ): Promise<Array<{ _id: string; orgId: string }>> {
    const rows = await this.rowsOf(
      '/* pipeshub:identity.user_memberships_by_email */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND u.email = $2 AND NOT u.is_deleted ORDER BY u.id',
      undefined,
      [stripNul(email, 'user', 'email').toLowerCase()],
    );
    return rows.map((r) => ({ _id: r.id, orgId: r.org_id }));
  }

  async listLiveFieldsByIds<K extends keyof UserDto>(
    ids: string[],
    fields: K[],
  ): Promise<Array<Pick<UserDto, K>>> {
    const list = oidsOf(ids);
    if (list.length === 0) return [];
    const rows = await this.rowsOf(
      '/* pipeshub:identity.user_live_fields_by_ids */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND u.id = ANY($2::text[]) AND NOT u.is_deleted ORDER BY u.id',
      undefined,
      [list],
    );
    return rows.map((r) => pick(r, fields));
  }

  async hasRemovedAccount(orgId: string, email: string): Promise<boolean> {
    return (
      (
        await this.rowsOf(
          '/* pipeshub:identity.user_has_removed */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND u.email = $2 AND u.is_deleted ORDER BY u.id',
          orgId,
          [stripNul(email, 'user', 'email').toLowerCase()],
        )
      ).length > 0
    );
  }

  // ---- writes
  async create(orgId: string, fields: UserFields, tx?: Tx): Promise<UserDto> {
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const made = await insertUser(k, fields, new Date());
      await settleHolds(k, [made._id]);
      return made;
    });
  }

  async createMany(
    orgId: string,
    rows: UserFields[],
    tx?: Tx,
  ): Promise<UserDto[]> {
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const now = new Date();
      const out: UserDto[] = [];
      for (const r of rows) out.push(await insertUser(k, r, now));
      if (out.length > 0)
        await settleHolds(
          k,
          out.map((u) => u._id),
        );
      return out;
    });
  }

  async updateProfile(
    orgId: string,
    id: string,
    fields: UserFields,
    tx?: Tx,
  ): Promise<UserDto | null> {
    const oid = oidOf(id);
    if (oid === undefined) return null;
    const updated = await inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const cur = await k.query<UserRow>(
        `/* pipeshub:identity.user_lock_live */ SELECT ${COLS} FROM identity.users u WHERE u.org_id = $1 AND u.id = $2::text AND NOT u.is_deleted FOR UPDATE`,
        [k.orgId, oid],
      );
      if (!cur.rows[0]) return null;
      const cols = writable(fields);
      const next = (f: string, dflt: unknown): unknown =>
        cols.some(([n]) => n === f) ? cols.find(([n]) => n === f)?.[2] : dflt;
      rule(
        next('kind', cur.rows[0].kind),
        next('role', cur.rows[0].role),
        next('email', cur.rows[0].email),
      );
      if (cols.length === 0) return dto(cur.rows[0]);
      const sets = cols.map(
        ([, c], i) =>
          `${c} = $${String(i + 3)}${c === 'address' ? '::jsonb' : ''}`,
      );
      const values = [k.orgId, oid, ...cols.map(([, , v]) => v), new Date()];
      sets.push(`updated_at = $${String(values.length)}`);
      const person = cur.rows[0].kind !== 'service';
      const leaves = person && next('isDeleted', false) === true;
      const moves =
        person && next('email', cur.rows[0].email) !== cur.rows[0].email;
      if (leaves) {
        await noteUsedAddresses(k, [cur.rows[0].email]);
        sets.push(REMOVAL_HOLD);
      } else if (moves) {
        values.push(await holdForMove(k, cur.rows[0]));
        sets.push(`push_hold = $${String(values.length)}`);
      }
      const { rows } = await k.query<UserRow>(
        `/* pipeshub:identity.user_update */ UPDATE identity.users u SET ${sets.join(', ')} WHERE u.org_id = $1 AND u.id = $2::text RETURNING ${COLS}`,
        values,
      );
      if (moves && !leaves) await settleHolds(k, [oid]);
      const row = rows[0] ? dto(rows[0]) : null;
      if (row && fields.isDeleted === true) {
        k.afterCommit(() => markMembershipsEnded([{ orgId, userId: row._id }]));
      }
      return row;
    });
    return updated;
  }

  async listRemovedSincePage(
    orgId: string,
    since: Date,
    after: string | null,
    limit: number,
  ): Promise<{
    rows: Array<{ id: string; removedAt: Date }>;
    next: string | null;
  }> {
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      // users_removed_by_time: this organisation's removed rows, by change time.
      const { rows } = await k.query<{ id: string; updated_at: Date }>(
        `/* pipeshub:identity.user_removed_since_page */ SELECT u.id, u.updated_at FROM identity.users u
          WHERE u.org_id = $1 AND u.is_deleted AND u.updated_at >= $2 AND ($3::text IS NULL OR u.id > $3::text)
          ORDER BY u.id LIMIT $4`,
        [k.orgId, since, after, limit],
      );
      return {
        rows: rows.map((r) => ({ id: r.id, removedAt: r.updated_at })),
        next:
          rows.length === limit ? (rows[rows.length - 1]?.id ?? null) : null,
      };
    });
  }

  async markDeleted(
    orgId: string,
    id: string,
    extra?: {
      signedOut?: boolean;
      deletedBy?: string;
      onlyMember?: boolean;
      onlyLive?: boolean;
      heirUserId?: string | null;
      handedOverProjects?: string[];
      heirProjectRoles?: HeirProjectRole[];
      deleteData?: boolean;
      undoCreate?: boolean;
    },
    tx?: Tx,
  ): Promise<UserDto | null> {
    const oid = oidOf(id);
    if (oid === undefined) return null;
    const removed = await inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      // Only the removal of a live account starts the grace window and stores the heir (the right side reads the old row).
      const sets = [
        'is_deleted = true',
        'updated_at = $3',
        'deleted_at = CASE WHEN u.is_deleted THEN u.deleted_at ELSE $3 END',
        REMOVAL_HOLD,
      ];
      const values: unknown[] = [k.orgId, oid, new Date()];
      if (extra?.signedOut) sets.push('has_logged_in = false');
      if (extra && 'deletedBy' in extra) {
        values.push(
          extra.deletedBy === undefined
            ? null
            : stripNul(extra.deletedBy, 'user', 'deletedBy'),
        );
        sets.push(`deleted_by = $${String(values.length)}`);
      }
      if (extra && 'heirUserId' in extra) {
        values.push(
          JSON.stringify({
            ...(extra.heirUserId
              ? {
                  heirUserId: oidOf(extra.heirUserId) ?? null,
                  ...(extra.handedOverProjects?.length
                    ? { handedOverProjects: extra.handedOverProjects }
                    : {}),
                  ...(extra.heirProjectRoles?.length
                    ? { heirProjectRoles: extra.heirProjectRoles }
                    : {}),
                }
              : {}),
            ...(extra.deleteData ? { deleteData: true } : {}),
          }),
        );
        sets.push(
          `purge = CASE WHEN u.is_deleted THEN u.purge ELSE $${String(values.length)}::jsonb END`,
        );
      }
      const { rows } = await k.query<UserRow>(
        `/* pipeshub:identity.user_mark_deleted */ UPDATE identity.users u SET ${sets.join(', ')} WHERE u.org_id = $1 AND u.id = $2::text${extra?.onlyMember ? " AND u.role <> 'admin'" : ''}${extra?.onlyLive ? ' AND NOT u.is_deleted' : ''} RETURNING ${COLS}`,
        values,
      );
      const row = rows[0] ? dto(rows[0]) : null;
      if (row && row.kind !== 'service' && !extra?.undoCreate)
        await noteUsedAddresses(k, [row.email]);
      // The person's sessions end with the membership, in the Python services too (once this commits).
      if (row)
        k.afterCommit(() => markMembershipsEnded([{ orgId, userId: row._id }]));
      return row;
    });
    return removed;
  }

  async restoreByEmails(
    orgId: string,
    emails: string[],
    tx?: Tx,
  ): Promise<UserDto[]> {
    if (emails.length === 0) return [];
    const list = emails.map((e) => stripNul(e, 'user', 'email').toLowerCase());
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      await k.query(
        "/* pipeshub:identity.user_restore */ UPDATE identity.users u SET is_deleted = false, role = 'member', deleted_at = NULL, purge = coalesce(u.purge, '{}'::jsonb) || jsonb_build_object('restoredAt', $4::bigint), updated_at = $3 WHERE u.org_id = $1 AND u.email = ANY($2::text[]) AND u.is_deleted AND u.purge->'requestedAt' IS NULL AND (u.kind = 'service' OR (u.push_hold IN ('full', 'unchecked') AND u.push_closed_life = u.push_life))",
        [k.orgId, list, new Date(), Date.now()],
      );
      const { rows } = await k.query<UserRow>(
        `/* pipeshub:identity.user_restored */ SELECT ${COLS} FROM identity.users u WHERE u.org_id = $1 AND u.email = ANY($2::text[]) AND NOT u.is_deleted ORDER BY u.id`,
        [k.orgId, list],
      );
      // `unchecked`: its address is looked up now
      await settleHolds(
        k,
        rows.map((r) => r.id),
      );
      return rows.map(withOpenRestore);
    });
  }

  async setOpenRestore(
    orgId: string,
    id: string,
    restoredAt: number,
    purge: UserPurgeState | null,
    tx?: Tx,
  ): Promise<void> {
    const oid = oidOf(id);
    if (oid === undefined) return;
    await inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      await k.query(
        "/* pipeshub:identity.user_set_open_restore */ UPDATE identity.users u SET purge = $4::jsonb WHERE u.org_id = $1 AND u.id = $2::text AND NOT u.is_deleted AND u.purge->'restoredAt' = to_jsonb($3::bigint)",
        [
          k.orgId,
          oid,
          restoredAt,
          purge ? JSON.stringify(stripNul(purge, 'user', 'purge')) : null,
        ],
      );
    });
  }

  async holdOpenRestore(
    orgId: string,
    id: string,
    restoredAt: number,
    tx?: Tx,
  ): Promise<boolean> {
    const oid = oidOf(id);
    if (oid === undefined) return false;
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      // As in `holdRemoved`: a removal updates the row, so it waits for the caller's commit, or comes first.
      const { rows } = await k.query(
        "/* pipeshub:identity.user_hold_open_restore */ SELECT 1 FROM identity.users u WHERE u.org_id = $1 AND u.id = $2::text AND NOT u.is_deleted AND u.purge->'restoredAt' = to_jsonb($3::bigint) FOR NO KEY UPDATE",
        [k.orgId, oid, restoredAt],
      );
      return rows.length > 0;
    });
  }

  async takeHeirProjectRole(
    orgId: string,
    id: string,
    restoredAt: number,
    projectId: string,
    tx?: Tx,
  ): Promise<boolean> {
    const oid = oidOf(id);
    if (oid === undefined) return false;
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const { rowCount } = await k.query(
        `/* pipeshub:identity.user_take_heir_project_role */ UPDATE identity.users u SET purge = jsonb_set(u.purge, '{heirProjectRoles}', COALESCE(
             (SELECT jsonb_agg(r) FROM jsonb_array_elements(u.purge->'heirProjectRoles') r WHERE r->>'projectId' <> $4::text), '[]'::jsonb))
           WHERE u.org_id = $1 AND u.id = $2::text AND NOT u.is_deleted AND u.purge->'restoredAt' = to_jsonb($3::bigint)
             AND u.purge->'heirProjectRoles' @> jsonb_build_array(jsonb_build_object('projectId', $4::text))`,
        [k.orgId, oid, restoredAt, projectId],
      );
      return rowCount === 1;
    });
  }

  async putBackHeirProjectRole(
    orgId: string,
    id: string,
    restoredAt: number,
    role: HeirProjectRole,
  ): Promise<void> {
    const oid = oidOf(id);
    if (oid === undefined) return;
    await inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      await k.query(
        `/* pipeshub:identity.user_put_back_heir_project_role */ UPDATE identity.users u SET purge = jsonb_set(u.purge, '{heirProjectRoles}',
             COALESCE(u.purge->'heirProjectRoles', '[]'::jsonb) || $4::jsonb)
           WHERE u.org_id = $1 AND u.id = $2::text AND NOT u.is_deleted AND u.purge->'restoredAt' = to_jsonb($3::bigint)
             AND NOT COALESCE(u.purge->'heirProjectRoles', '[]'::jsonb) @> jsonb_build_array(jsonb_build_object('projectId', $5::text))`,
        [k.orgId, oid, restoredAt, JSON.stringify([role]), role.projectId],
      );
    });
  }

  async findHolders(
    orgId: string,
    addresses: string[],
  ): Promise<AddressHolder[]> {
    if (addresses.length === 0) return [];
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<AddressHolder>(
        `/* pipeshub:identity.user_holders */ SELECT lower(u.email) AS address, u.id AS "accountId", u.push_hold AS hold, u.push_life AS life, u.is_disabled AS "switchedOff"
          FROM identity.users u WHERE u.org_id = $1 AND u.email = ANY($2::text[]) AND NOT u.is_deleted AND u.kind <> 'service' ORDER BY u.id`,
        [k.orgId, addresses.map((a) => a.toLowerCase())],
      );
      return rows;
    });
  }

  async givenUpAmong(orgId: string, addresses: string[]): Promise<string[]> {
    if (addresses.length === 0) return [];
    return inUnit(undefined, { write: false }, (k) => {
      assertOrg(k, orgId);
      return removedWith(k, addresses);
    });
  }

  /** Nothing to do: the trigger hold_unaware_write writes the holds of an older release with its own statement. */
  settleOlderWrites(): Promise<number> {
    return Promise.resolve(0);
  }

  /** None: users_return_needs_closing refuses the row. */
  backWithoutClose(): Promise<AccountToClose[]> {
    return Promise.resolve([]);
  }

  holdChanged(): Promise<ChangedAccount[]> {
    return Promise.resolve([]);
  }

  noteClosedAfterReturn(): Promise<number> {
    return Promise.resolve(0);
  }

  async liftHold(
    orgId: string,
    id: string,
    address: string,
    life: string | null,
  ): Promise<boolean> {
    const [oid] = oidsOf([id]);
    if (!oid) return false;
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const { rowCount } = await k.query(
        `/* pipeshub:identity.user_lift_hold */ UPDATE identity.users u SET push_hold = NULL
          WHERE u.org_id = $1 AND u.id = $2::text AND u.email = $3 AND u.push_hold = 'full' AND u.push_life IS NOT DISTINCT FROM $4
            AND u.push_closed_life IS NOT DISTINCT FROM u.push_life
            AND NOT u.is_deleted AND NOT u.is_disabled AND u.kind <> 'service'`,
        [k.orgId, oid, address.toLowerCase(), life],
      );
      return rowCount === 1;
    });
  }

  async prepareReturn(orgId: string, ids: string[]): Promise<AccountToClose[]> {
    const list = oidsOf(ids);
    if (list.length === 0) return [];
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      await k.query(
        `/* pipeshub:identity.user_return_hold */ UPDATE identity.users u SET push_hold = CASE WHEN u.push_hold = 'unchecked' THEN u.push_hold ELSE 'full' END, push_life = gen_random_uuid()::text
          WHERE u.org_id = $1 AND u.id = ANY($2::text[]) AND (u.is_deleted OR u.is_disabled) AND u.kind <> 'service'
            AND (u.push_hold IS NULL OR u.push_hold NOT IN ('full', 'unchecked') OR u.push_life IS NULL)`,
        [k.orgId, list],
      );
      const { rows } = await k.query<AccountToClose>(
        `/* pipeshub:identity.user_to_close */ SELECT u.id, u.push_life AS life FROM identity.users u
          WHERE u.org_id = $1 AND u.id = ANY($2::text[]) AND (u.is_deleted OR u.is_disabled) AND u.kind <> 'service' AND u.push_closed_life IS DISTINCT FROM u.push_life ORDER BY u.id`,
        [k.orgId, list],
      );
      return rows.map((r) => ({ id: r.id, life: r.life }));
    });
  }

  async suspend(orgId: string, id: string): Promise<boolean> {
    const oid = oidOf(id);
    if (oid === undefined) return false;
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{ email: string }>(
        `/* pipeshub:identity.user_suspend */ UPDATE identity.users u SET is_disabled = true, push_hold = 'full', push_life = gen_random_uuid()::text, updated_at = $3
          WHERE u.org_id = $1 AND u.id = $2::text AND NOT u.is_deleted AND NOT u.is_disabled AND u.kind <> 'service' RETURNING u.email`,
        [k.orgId, oid, new Date()],
      );
      if (rows.length === 0) return false;
      await noteUsedAddresses(
        k,
        rows.map((r) => r.email),
      );
      return true;
    });
  }

  async reinstate(orgId: string, id: string): Promise<boolean> {
    const oid = oidOf(id);
    if (oid === undefined) return false;
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const { rowCount } = await k.query(
        `/* pipeshub:identity.user_reinstate */ UPDATE identity.users u SET is_disabled = false, updated_at = $3
          WHERE u.org_id = $1 AND u.id = $2::text AND NOT u.is_deleted AND u.is_disabled AND u.kind <> 'service'
            AND u.push_hold IN ('full', 'unchecked') AND u.push_closed_life = u.push_life`,
        [k.orgId, oid, new Date()],
      );
      // `unchecked`: its address is looked up now
      if (rowCount === 1) await settleHolds(k, [oid]);
      return rowCount === 1;
    });
  }

  async noteClosed(
    orgId: string,
    accounts: AccountToClose[],
  ): Promise<boolean> {
    if (accounts.length === 0) return true;
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const { rowCount } = await k.query(
        `/* pipeshub:identity.user_note_closed */ UPDATE identity.users u SET push_closed_life = a.life FROM unnest($2::text[], $3::text[]) AS a(id, life)
          WHERE u.org_id = $1 AND u.id = a.id AND u.push_life = a.life AND (u.is_deleted OR u.is_disabled)`,
        [k.orgId, accounts.map((a) => a.id), accounts.map((a) => a.life)],
      );
      return rowCount === accounts.length;
    });
  }

  async settleHolds(orgId: string, ids: string[], tx?: Tx): Promise<void> {
    const list = oidsOf(ids);
    if (list.length === 0) return;
    await inUnit(tx, { write: true }, (k) => {
      assertOrg(k, orgId);
      return settleHolds(k, list);
    });
  }

  async stampDeletedAt(
    orgId: string,
    at: Date,
    limit: number,
  ): Promise<number> {
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const { rowCount } = await k.query(
        `/* pipeshub:identity.user_stamp_deleted_at */ UPDATE identity.users u SET deleted_at = $2
          WHERE u.org_id = $1 AND u.id IN (SELECT x.id FROM identity.users x WHERE x.org_id = $1 AND x.is_deleted AND x.deleted_at IS NULL ORDER BY x.id LIMIT $3)`,
        [k.orgId, at, limit],
      );
      return rowCount ?? 0;
    });
  }

  async listPurgeDue(
    orgId: string,
    cutoff: Date,
    limit: number,
    after?: { deletedAt: Date; id: string },
  ): Promise<UserDto[]> {
    return (
      await this.rowsOf(
        '/* pipeshub:identity.user_list_purge_due */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND u.is_deleted AND u.deleted_at <= $2 AND ($4::timestamptz IS NULL OR u.deleted_at > $4::timestamptz OR (u.deleted_at = $4::timestamptz AND u.id > $5::text)) ORDER BY u.deleted_at, u.id LIMIT $3',
        orgId,
        [
          cutoff,
          limit,
          after?.deletedAt ?? null,
          after ? (oidOf(after.id) ?? after.id) : null,
        ],
      )
    ).map(dto);
  }

  async setPurgeState(
    orgId: string,
    id: string,
    deletedAt: Date | null,
    purge: UserPurgeState | null,
    tx?: Tx,
    opts?: { whileRequestedAt?: number | null },
  ): Promise<boolean> {
    const oid = oidOf(id);
    if (oid === undefined) return false;
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const { rowCount } = await k.query(
        "/* pipeshub:identity.user_set_purge */ UPDATE identity.users u SET purge = $4::jsonb WHERE u.org_id = $1 AND u.id = $2::text AND u.is_deleted AND u.deleted_at IS NOT DISTINCT FROM $3::timestamptz AND ($5::numeric IS NULL OR (u.purge->>'requestedAt')::numeric = $5::numeric) AND (NOT $6::boolean OR u.purge->'requestedAt' IS NULL)",
        [
          k.orgId,
          oid,
          deletedAt,
          purge ? JSON.stringify(stripNul(purge, 'user', 'purge')) : null,
          opts?.whileRequestedAt ?? null,
          opts?.whileRequestedAt === null,
        ],
      );
      return (rowCount ?? 0) > 0;
    });
  }

  /** Its credential row goes with it (the foreign key cascades). */
  async hardDeleteIfStillDeleted(
    orgId: string,
    id: string,
    deletedAt: Date,
  ): Promise<boolean> {
    const oid = oidOf(id);
    if (oid === undefined) return false;
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<Pick<UserRow, 'email' | 'kind'>>(
        '/* pipeshub:identity.user_hard_delete_if_still_deleted */ DELETE FROM identity.users u WHERE u.org_id = $1 AND u.id = $2::text AND u.is_deleted AND u.deleted_at = $3 RETURNING u.email, u.kind',
        [k.orgId, oid, deletedAt],
      );
      if (rows[0] && rows[0].kind !== 'service')
        await noteUsedAddresses(k, [rows[0].email]);
      return rows.length > 0;
    });
  }

  async promoteToAdmin(orgId: string, ids: string[], tx?: Tx): Promise<void> {
    const list = oidsOf(ids);
    if (list.length === 0) return;
    await inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const service = await k.query(
        "/* pipeshub:identity.user_promote_check */ SELECT 1 FROM identity.users u WHERE u.org_id = $1 AND u.id = ANY($2::text[]) AND u.kind = 'service' AND NOT u.is_deleted LIMIT 1",
        [k.orgId, list],
      );
      if (service.rows.length > 0) throw serviceAccountAdminRoleError();
      await k.query(
        "/* pipeshub:identity.user_promote */ UPDATE identity.users u SET role = 'admin', updated_at = $3 WHERE u.org_id = $1 AND u.id = ANY($2::text[]) AND NOT u.is_deleted",
        [k.orgId, list, new Date()],
      );
    });
  }

  async setRole(orgId: string, id: string, role: UserRole): Promise<void> {
    const oid = oidOf(id);
    if (oid === undefined) return;
    await inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      if (role === 'admin') {
        const service = await k.query(
          "/* pipeshub:identity.user_role_check */ SELECT 1 FROM identity.users u WHERE u.org_id = $1 AND u.id = $2::text AND u.kind = 'service'",
          [k.orgId, oid],
        );
        if (service.rows.length > 0) throw serviceAccountAdminRoleError();
      }
      await k.query(
        '/* pipeshub:identity.user_set_role */ UPDATE identity.users u SET role = $3, updated_at = $4 WHERE u.org_id = $1 AND u.id = $2::text AND NOT u.is_deleted',
        [k.orgId, oid, role, new Date()],
      );
    });
  }

  async holdLiveAdmin(orgId: string, id: string, tx?: Tx): Promise<boolean> {
    const oid = oidOf(id);
    if (oid === undefined) return false;
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      // FOR SHARE: a demotion or removal updates the row, so it waits for the caller's commit, or the caller, coming
      // second, re-reads the row as it committed and finds no admin.
      const { rows } = await k.query(
        "/* pipeshub:identity.user_hold_live_admin */ SELECT 1 FROM identity.users u WHERE u.org_id = $1 AND u.id = $2::text AND u.role = 'admin' AND u.kind <> 'service' AND NOT u.is_deleted AND NOT u.is_disabled FOR SHARE",
        [k.orgId, oid],
      );
      return rows.length > 0;
    });
  }

  async holdRemoved(
    orgId: string,
    id: string,
    deletedAt: Date | null,
    tx?: Tx,
  ): Promise<UserPurgeState | null> {
    const oid = oidOf(id);
    if (oid === undefined) return null;
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      // A restore updates the row, so it waits for the caller's commit, or comes first and nothing is found. Not FOR
      // SHARE: two callers that then write the row would wait for each other.
      const { rows } = await k.query<Pick<UserRow, 'purge'>>(
        '/* pipeshub:identity.user_hold_removed */ SELECT u.purge FROM identity.users u WHERE u.org_id = $1 AND u.id = $2::text AND u.is_deleted AND u.deleted_at IS NOT DISTINCT FROM $3::timestamptz FOR NO KEY UPDATE',
        [k.orgId, oid, deletedAt],
      );
      return rows[0] ? (rows[0].purge ?? {}) : null;
    });
  }

  async lockOrgAdminChanges(orgId: string, tx: Tx): Promise<void> {
    await inUnit(tx, { write: true }, (k) =>
      Promise.resolve(assertOrg(k, orgId)),
    );
    await this.lockOrgsAdminChanges([orgId], tx);
  }

  /**
   * An advisory lock per organization, which one unit can take for many (row-level security shows it one). The row of
   * the unit's own organization is locked too: servers of an earlier version order admin changes by it alone. Not FOR
   * UPDATE, which would block every insert that refers to the organization while the lock is held.
   */
  async lockOrgsAdminChanges(orgIds: readonly string[], tx: Tx): Promise<void> {
    await inUnit(tx, { write: true }, async (k) => {
      await k.query(
        `/* pipeshub:identity.org_admin_changes_advisory */ SELECT pg_advisory_xact_lock(hashtextextended('org-admin:' || t.id, 0))
          FROM unnest($1::text[]) WITH ORDINALITY AS t(id, at) ORDER BY t.at`,
        [orgIds.map((id) => id.toLowerCase())],
      );
      if (orgIds.includes(k.orgId)) {
        await k.query(
          '/* pipeshub:identity.org_lock_admin_changes */ SELECT 1 FROM identity.orgs o WHERE o.org_id = $1 AND NOT o.is_deleted FOR NO KEY UPDATE',
          [k.orgId],
        );
      }
    });
  }

  async assertOrgAdminChangesLocked(_orgId: string, tx: Tx): Promise<void> {
    // Any statement of the transaction: it fails when the connection, and with it the locks, is gone.
    await inUnit(tx, { write: false }, async (k) => {
      await k.query('/* pipeshub:identity.org_admin_changes_alive */ SELECT 1');
    });
  }

  // PostgreSQL units are always transactions, so admin changes take lockOrgAdminChanges
  // and never reach this; passing `fn` through would look like a lease and be none.
  withAdminLease<T>(): Promise<T> {
    return Promise.reject(
      new Error(
        'withAdminLease is for a standalone MongoDB; PostgreSQL serialises admin changes with lockOrgAdminChanges',
      ),
    );
  }

  async deleteById(id: string): Promise<void> {
    const oid = oidOf(id);
    if (oid === undefined) return;
    await inUnit(undefined, { write: true }, (k) =>
      k.query(
        '/* pipeshub:identity.user_delete */ DELETE FROM identity.users u WHERE u.org_id = $1 AND u.id = $2::text',
        [k.orgId, oid],
      ),
    );
  }

  /**
   * Deletes a removed account for good. Its credential row goes with it (the foreign key cascades).
   */
  async deleteRemoved(
    orgId: string,
    id: string,
    opts?: { undoCreate?: boolean },
  ): Promise<boolean> {
    const oid = oidOf(id);
    if (oid === undefined) return false;
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<Pick<UserRow, 'email' | 'kind'>>(
        '/* pipeshub:identity.user_delete_removed */ DELETE FROM identity.users u WHERE u.org_id = $1 AND u.id = $2::text AND u.is_deleted RETURNING u.email, u.kind',
        [k.orgId, oid],
      );
      if (rows[0] && rows[0].kind !== 'service' && !opts?.undoCreate)
        await noteUsedAddresses(k, [rows[0].email]);
      return rows.length > 0;
    });
  }

  async listRemovedIdsByEmail(orgId: string, email: string): Promise<string[]> {
    return (
      await this.rowsOf(
        '/* pipeshub:identity.user_list_removed_ids */ SELECT @{COLS} FROM identity.users u WHERE u.org_id = $1 AND u.email = $2 AND u.is_deleted ORDER BY u.id',
        orgId,
        [stripNul(email, 'user', 'email').toLowerCase()],
      )
    ).map((r) => r.id);
  }

  async releaseRemovedAddress(
    orgId: string,
    id: string,
    email: string,
    replacement: string,
    tx?: Tx,
  ): Promise<UserDto | null> {
    const oid = oidOf(id);
    if (oid === undefined) return null;
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<UserRow>(
        `/* pipeshub:identity.user_release_removed_address */ UPDATE identity.users u SET email = $4, updated_at = $5
          WHERE u.org_id = $1 AND u.id = $2::text AND u.email = $3 AND u.is_deleted RETURNING ${COLS}`,
        [
          k.orgId,
          oid,
          stripNul(email, 'user', 'email').toLowerCase(),
          stripNul(replacement, 'user', 'email').toLowerCase(),
          new Date(),
        ],
      );
      if (rows[0] && rows[0].kind !== 'service')
        await noteUsedAddresses(k, [email]);
      return rows[0] ? dto(rows[0]) : null;
    });
  }

  async setDisabledByEmailDomain(
    orgId: string,
    domain: string,
    exceptId: string | undefined,
    disabled: boolean,
  ): Promise<number> {
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const except = exceptId === undefined ? undefined : oidOf(exceptId);
      const { rows } = await k.query(
        `/* pipeshub:identity.user_set_disabled_by_domain */ UPDATE identity.users u SET is_disabled = $3, updated_at = $4
          WHERE u.org_id = $1 AND NOT u.is_deleted AND u.email LIKE $2 ESCAPE '\\' AND ($5::text IS NULL OR u.id <> $5::text) AND ($3 OR u.push_closed_life IS NOT DISTINCT FROM u.push_life) RETURNING u.id`,
        [
          k.orgId,
          `%@${likeEscape(stripNul(domain, 'user', 'domain').toLowerCase())}`,
          disabled,
          new Date(),
          except ?? null,
        ],
      );
      return rows.length;
    });
  }

  async disableEnabledAccounts(orgId: string): Promise<string[]> {
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{ id: string }>(
        `/* pipeshub:identity.user_disable_enabled */ UPDATE identity.users u SET is_disabled = true, updated_at = $2
          WHERE u.org_id = $1 AND NOT u.is_deleted AND NOT u.is_disabled RETURNING u.id`,
        [k.orgId, new Date()],
      );
      return rows.map((r) => r.id).sort();
    });
  }

  async setAccountsDisabled(
    orgId: string,
    ids: string[],
    disabled: boolean,
  ): Promise<number> {
    const list = oidsOf(ids);
    if (list.length === 0) return 0;
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query(
        `/* pipeshub:identity.user_set_disabled */ UPDATE identity.users u SET is_disabled = $3, updated_at = $4
          WHERE u.org_id = $1 AND u.id = ANY($2::text[]) AND NOT u.is_deleted AND u.is_disabled <> $3 AND ($3 OR u.push_closed_life IS NOT DISTINCT FROM u.push_life) RETURNING u.id`,
        [k.orgId, list, disabled, new Date()],
      );
      return rows.length;
    });
  }

  async changeEmail(
    id: string,
    email: string,
    extra?: { onlyLive?: boolean },
  ): Promise<UserDto | null> {
    return this.moveAddress(id, email, extra?.onlyLive === true);
  }

  async correctEmail(id: string, email: string): Promise<void> {
    await this.moveAddress(id, email);
  }

  /**
   * Moves the account's address. A taken address is the unique key of (organisation, address) refusing the update.
   * With `onlyLive` a removed account is left as it is; the row lock orders this against a concurrent removal.
   */
  private async moveAddress(
    id: string,
    email: string,
    onlyLive = false,
  ): Promise<UserDto | null> {
    const oid = oidOf(id);
    if (oid === undefined) return null;
    const next = stripNul(email, 'user', 'email').toLowerCase();
    return inUnit(undefined, { write: true }, async (k) => {
      const cur = await k.query<UserRow>(
        `/* pipeshub:identity.user_lock */ SELECT ${COLS} FROM identity.users u WHERE u.org_id = $1 AND u.id = $2::text FOR UPDATE`,
        [k.orgId, oid],
      );
      const row = cur.rows[0];
      if (!row || (onlyLive && row.is_deleted)) return null;
      rule(row.kind, row.role, next);
      const moves = row.kind !== 'service' && row.email !== next;
      const hold = moves ? await holdForMove(k, row) : null;
      const { rows } = await k.query<UserRow>(
        `/* pipeshub:identity.user_set_email */ UPDATE identity.users u SET email = $3, updated_at = $4, push_hold = COALESCE($5, u.push_hold) WHERE u.org_id = $1 AND u.id = $2::text RETURNING ${COLS}`,
        [k.orgId, oid, next, new Date(), hold],
      );
      if (moves) await settleHolds(k, [oid]);
      return rows[0] ? dto(rows[0]) : null;
    });
  }

  // ---- service accounts
  async enableServiceAccount(orgId: string, id: string): Promise<boolean> {
    const oid = oidOf(id);
    if (oid === undefined) return false;
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query(
        "/* pipeshub:identity.service_enable */ UPDATE identity.users u SET is_disabled = false, updated_at = $3 WHERE u.org_id = $1 AND u.id = $2::text AND u.kind = 'service' AND NOT u.is_deleted AND u.restore_op_id IS NULL RETURNING u.id",
        [k.orgId, oid, new Date()],
      );
      return rows.length > 0;
    });
  }

  async updateServiceAccount(
    orgId: string,
    id: string,
    changes: Record<string, unknown>,
  ): Promise<boolean> {
    const oid = oidOf(id);
    if (oid === undefined) return false;
    const cols = writable(changes);
    if (cols.length === 0) return false;
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const sets = cols.map(
        ([, c], i) =>
          `${c} = $${String(i + 3)}${c === 'address' ? '::jsonb' : ''}`,
      );
      const res = await k.query(
        `/* pipeshub:identity.service_update */ UPDATE identity.users u SET ${sets.join(', ')}, updated_at = $${String(cols.length + 3)}
          WHERE u.org_id = $1 AND u.id = $2::text AND u.kind = 'service' AND NOT u.is_deleted`,
        [k.orgId, oid, ...cols.map(([, , v]) => v), new Date()],
      );
      return (res.rowCount ?? 0) > 0;
    });
  }
}

function summary(r: UserRow): MemberSummaryDto {
  return {
    _id: r.id,
    ...(r.full_name !== null && { fullName: r.full_name }),
    ...(r.first_name !== null && { firstName: r.first_name }),
    ...(r.last_name !== null && { lastName: r.last_name }),
    email: r.email,
  };
}
