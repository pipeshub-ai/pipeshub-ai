/**
 * PostgreSQL implementation of the activity repository (`DOC_STORE=postgres`). A row names its organisation and is written in
 * the unit of that organisation of work; an attempt made before the person is known to one goes through the identity function
 * for pre-organisation activity. The newest session-ending row is read per type from the index and merged, so the hot read
 * touches a handful of rows however long the history is.
 */
import { ValidationError } from '../../errors/validation.error';
import { stripNul } from '../strip-nul';
import {
  asOrg,
  assertOrg,
  inPreOrgUnit,
  inUnit,
  newObjectId,
  orgForKey,
  oidOf,
  outsideUnit,
} from '../pg-util';
import { getCurrentOrgId, spawnDetached } from '../../context/orgContext';
import {
  SESSION_INVALIDATING_ACTIVITIES,
  USER_ACTIVITY_TYPES,
  USER_LOGIN_MODES,
  userActivitiesType,
} from '../../utils/userActivities.utils';
import { markSessionEndingActivities } from '../../utils/session-ended-marker';
import { ensureSessionClock, sessionNow } from '../../utils/session-clock';
import type {
  ActivityDto,
  ActivityPurgeOptions,
  ActivityPurgePage,
  ActivityRepository,
  NewActivity,
} from './types';
import { pgLiveOrgIds } from '../live-orgs-pg';
import type { Tx } from '../uow';
import { kernelTx } from '../pg';
import type { Importable, ImportStats, NeutralDoc } from '../import';
import { importActivityDocs } from './pg-import';

const TYPES: ReadonlySet<string> = new Set(USER_ACTIVITY_TYPES);
const MODES: ReadonlySet<string> = new Set(USER_LOGIN_MODES);

interface ActivityRow {
  id: string;
  user_id: string | null;
  email: string | null;
  activity_type: string;
  login_mode: string | null;
  ip_address: string;
  is_deleted: boolean;
  created_at: Date;
  updated_at: Date;
}

const refuse = (what: string): never => {
  throw new ValidationError(what, []);
};

/** The checks the document schema made on every entry: a known type and mode, and an address to go with it. */
export function checkActivity(e: NewActivity): NewActivity {
  if (!TYPES.has(e.activityType))
    refuse(`unknown activity type ${e.activityType}`);
  if (typeof e.ipAddress !== 'string' || e.ipAddress === '')
    refuse('ipAddress is required');
  if (e.loginMode !== undefined && !MODES.has(e.loginMode))
    refuse(`unknown login mode ${e.loginMode}`);
  return stripNul(e, 'activity', 'entry');
}

function dto(r: ActivityRow, orgId: string): ActivityDto {
  const o: Record<string, unknown> = {
    _id: r.id,
    orgId,
    activityType: r.activity_type,
    ipAddress: r.ip_address,
    isDeleted: r.is_deleted,
    createdAt: r.created_at,
    updatedAt: r.updated_at,
  };
  if (r.user_id !== null) o.userId = r.user_id;
  if (r.email !== null) o.email = r.email;
  if (r.login_mode !== null) o.loginMode = r.login_mode;
  return o as unknown as ActivityDto;
}

const COLS =
  'a.id, a.user_id, a.email, a.activity_type, a.login_mode, a.ip_address, a.is_deleted, a.created_at, a.updated_at';

/**
 * An attempt made before the person is known to an organisation is kept in the install's organisation (the bound one, else the
 * oldest that is not removed), as that organisation's own row. With no organisation yet there is nobody to attribute it to: nothing is kept.
 */
export async function recordBeforeOrg(entry: NewActivity): Promise<void> {
  const e = checkActivity({ ...entry });
  const org = await orgForKey(() =>
    inPreOrgUnit({ write: false }, async (k) => {
      const { rows } = await k.query<{ id: string | null }>(
        '/* pipeshub:identity.oldest_org */ SELECT identity.oldest_org() AS id',
      );
      return rows[0]?.id ?? null;
    }),
  );
  if (org === null) return;
  await asOrg(org, () =>
    new PgActivityRepository().recordMany([
      { ...e, orgId: org, email: e.email?.toLowerCase() },
    ]),
  );
}

// a page row past the cutoff that no read can return: removed, anonymous, or not its person's newest live row of its type
const TRIMMABLE = `p.created_at < $4 AND (p.is_deleted OR p.user_id IS NULL OR EXISTS (
  SELECT 1 FROM identity.user_activities n
   WHERE n.org_id = $1 AND n.user_id = p.user_id AND n.activity_type = p.activity_type AND NOT n.is_deleted
     AND (n.created_at, n.id) > (p.created_at, p.id)))`;

/**
 * One page (in id order, after `after`) of the organisation's activity rows: deletes those created before `cutoff` that no read can
 * return (see `ActivityRepository.purgeBatch`), or with `dryRun` only counts them. `last` is the page's highest id, null once the
 * organisation has no rows past `after`.
 */
export async function trimActivitiesPage(
  orgId: string,
  after: string,
  cutoff: Date,
  limit: number,
  dryRun = false,
): Promise<{ last: string | null; removed: number; scanned: number }> {
  const gone = dryRun
    ? `gone AS (SELECT 1 FROM page p WHERE ${TRIMMABLE})`
    : `gone AS (DELETE FROM identity.user_activities a USING page p WHERE a.org_id = $1 AND a.id = p.id AND ${TRIMMABLE} RETURNING 1)`;
  return asOrg(orgId, () =>
    inUnit(undefined, { write: !dryRun, fresh: true }, async (k) => {
      const { rows } = await k.query<{
        last: string | null;
        removed: number;
        scanned: number;
      }>(
        `/* pipeshub:identity.activity_trim */ WITH page AS (
            SELECT o.id, o.user_id, o.activity_type, o.is_deleted, o.created_at FROM identity.user_activities o
             WHERE o.org_id = $1 AND o.id > $2::text ORDER BY o.id LIMIT $3),
          ${gone}
          SELECT (SELECT max(id) FROM page) AS last, (SELECT count(*) FROM gone)::int AS removed,
                 (SELECT count(*) FROM page)::int AS scanned`,
        [k.orgId, after, limit, cutoff],
      );
      return rows[0] ?? { last: null, removed: 0, scanned: 0 };
    }),
  );
}

export class PgActivityRepository implements ActivityRepository, Importable {
  /** The migration copy: see ./pg-import. */
  importBatch(
    collection: string,
    docs: NeutralDoc[],
    tx: Tx,
  ): Promise<ImportStats> {
    return importActivityDocs(kernelTx(tx), collection, docs);
  }
  async record(entry: NewActivity): Promise<void> {
    await this.recordMany([entry]);
  }

  async deleteForUser(orgId: string, userId: string): Promise<number> {
    const user = oidOf(userId);
    if (user === undefined) return 0;
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const { rowCount } = await k.query(
        '/* pipeshub:identity.activity_delete_for_user */ DELETE FROM identity.user_activities WHERE org_id = $1 AND user_id = $2',
        [k.orgId, user],
      );
      return rowCount ?? 0;
    });
  }

  async recordMany(entries: NewActivity[]): Promise<void> {
    const checked = entries.map(checkActivity);
    const named = checked.filter((e) => e.orgId !== undefined);
    const anonymous = checked.filter((e) => e.orgId === undefined);
    if (named.length > 0) {
      // The shared session clock, so the time of a row is comparable with the start of a session another instance stamped.
      await ensureSessionClock();
      const now = new Date(sessionNow());
      // One unit per organisation: a person in several organisations has a row in each, and a unit belongs to one. The ones
      // for another organisation than the caller run on their own, outside the caller unit, as that organisation.
      const byOrg = new Map<string, NewActivity[]>();
      for (const e of named) {
        const group = byOrg.get(e.orgId as string) ?? [];
        group.push(e);
        byOrg.set(e.orgId as string, group);
      }
      // The caller's own organisation first, then the others whatever happens to one of them: a failing group neither
      // leaves the caller's own rows unwritten nor stops the groups after it. The first failure is raised once all were tried.
      const own = getCurrentOrgId();
      const groups = [...byOrg].sort(
        ([a], [b]) => Number(b === own) - Number(a === own),
      );
      let failure: Error | undefined;
      for (const [org, rows] of groups) {
        const write = (): Promise<void> => this.writeForOrg(rows, now);
        try {
          if (org === own) await write();
          else await outsideUnit(() => spawnDetached(() => asOrg(org, write)));
        } catch (error) {
          failure ??= error instanceof Error ? error : new Error(String(error));
        }
      }
      if (failure !== undefined) throw failure;
    }
    for (const e of anonymous) {
      if (e.email === undefined || e.email === '')
        refuse('an activity needs an organisation or an address');
      await recordBeforeOrg(e);
    }
  }

  /** The rows of one organisation, in the unit of that organisation (the open one when it is that organisation). */
  private async writeForOrg(named: NewActivity[], now: Date): Promise<void> {
    await inUnit(undefined, { write: true }, async (k) => {
      for (const e of named) assertOrg(k, e.orgId as string);
      const userIds = named.map((e) => {
        if (e.userId === undefined) return null;
        return oidOf(e.userId) ?? refuse('userId is not an id');
      });
      await k.query(
        `/* pipeshub:identity.activity_record */ INSERT INTO identity.user_activities
            (org_id, id, user_id, email, activity_type, login_mode, ip_address, created_at, updated_at)
            SELECT $1, u.id, u.user_id, u.email, u.activity_type, u.login_mode, u.ip_address, $8::timestamptz, $8::timestamptz
              FROM unnest($2::text[], $3::text[], $4::text[], $5::text[], $6::text[], $7::text[]) AS u(id, user_id, email, activity_type, login_mode, ip_address)`,
        [
          k.orgId,
          named.map(() => newObjectId()),
          userIds,
          named.map((e) => e.email?.toLowerCase() ?? null),
          named.map((e) => e.activityType),
          named.map((e) => e.loginMode ?? null),
          named.map((e) => e.ipAddress),
          now,
        ],
      );
      // After the commit of whichever unit this joined: a rolled-back write leaves no record for the Python services.
      k.afterCommit(() =>
        markSessionEndingActivities(
          // the marker keys use the ids as stored (lower case), the ones the Python services look up
          named.map((e, i) => ({
            ...e,
            userId: userIds[i] ?? e.userId,
            createdAt: now,
          })),
        ),
      );
    });
  }

  /** Each organisation in turn, as that organisation, in id order; `next` is `<org>:<last id>`. */
  async purgeBatch(opts: ActivityPurgeOptions): Promise<ActivityPurgePage> {
    const pos = /^([0-9a-f]{24}):([0-9a-f]{0,24})$/.exec(opts.after ?? '');
    const orgs =
      opts.orgId !== undefined
        ? [opts.orgId]
        : await pgLiveOrgIds('janitor.userActivities');
    const at = pos ? orgs.findIndex((o) => o >= (pos[1] as string)) : 0;
    const org = orgs[at];
    if (at < 0 || org === undefined)
      return { scanned: 0, deleted: 0, kept: 0, next: null };
    const after = pos && pos[1] === org ? (pos[2] as string) : '';
    const page = await trimActivitiesPage(
      org,
      after,
      opts.cutoff,
      opts.limit,
      opts.dryRun,
    );
    const following = orgs[at + 1];
    let next: string | null = null;
    if (page.last !== null && page.scanned >= opts.limit)
      next = `${org}:${page.last}`;
    else if (following !== undefined) next = `${following}:`;
    return {
      scanned: page.scanned,
      deleted: page.removed,
      kept: page.scanned - page.removed,
      next,
    };
  }

  async listSessionEndingSince(
    userIds: string[],
    since: Date,
  ): Promise<ActivityDto[]> {
    const ids = userIds.flatMap((i) => oidOf(i) ?? []);
    if (ids.length === 0) return [];
    return inUnit(undefined, { write: false }, async (k) => {
      const { rows } = await k.query<ActivityRow>(
        `/* pipeshub:identity.activity_session_ending_since */ SELECT ${COLS} FROM identity.user_activities a
          WHERE a.org_id = $1 AND a.user_id = ANY($2::text[]) AND NOT a.is_deleted AND a.activity_type = ANY($3::text[]) AND a.created_at >= $4
          ORDER BY a.created_at DESC, a.id DESC`,
        [k.orgId, ids, [...SESSION_INVALIDATING_ACTIVITIES], since],
      );
      return rows.map((r) => dto(r, k.orgId));
    });
  }

  async latestSessionEnding(
    userId: string,
    orgId: string,
  ): Promise<ActivityDto | null> {
    return this.latest(userId, orgId, [...SESSION_INVALIDATING_ACTIVITIES]);
  }

  async latestPasswordChange(
    userId: string,
    orgId: string,
  ): Promise<ActivityDto | null> {
    return this.latest(userId, orgId, [userActivitiesType.PASSWORD_CHANGED]);
  }

  private async latest(
    userId: string,
    orgId: string,
    types: string[],
  ): Promise<ActivityDto | null> {
    const uid = oidOf(userId);
    if (uid === undefined) return null;
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<ActivityRow>(
        `/* pipeshub:identity.activity_latest */ SELECT ${COLS}
           FROM unnest($3::text[]) AS t(type)
           CROSS JOIN LATERAL (SELECT ${COLS} FROM identity.user_activities a
              WHERE a.org_id = $1 AND a.user_id = $2::text AND NOT a.is_deleted AND a.activity_type = t.type
              ORDER BY a.created_at DESC, a.id DESC LIMIT 1) a
           ORDER BY a.created_at DESC, a.id DESC LIMIT 1`,
        [k.orgId, uid, types],
      );
      return rows[0] ? dto(rows[0], k.orgId) : null;
    });
  }
}
