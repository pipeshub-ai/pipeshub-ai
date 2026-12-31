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
import { forEnumeratedOrg, getCurrentOrgId } from '../../context/orgContext';
import {
  LAST_ACTIVE_ACTIVITIES,
  SESSION_INVALIDATING_ACTIVITIES,
  USER_ACTIVITY_TYPES,
  USER_LOGIN_MODES,
  userActivitiesType,
} from '../../utils/userActivities.utils';
import { markSessionEndingActivities } from '../../utils/session-ended-marker';
import { ensureSessionClock, sessionEndNow } from '../../utils/session-clock';
import type {
  AccountChange,
  ActivityAgeRow,
  ActivityDto,
  ActivityKey,
  ActivityRepository,
  NewActivity,
  SessionEndingPage,
} from './types';
import type { Tx } from '../uow';
import { kernelTx } from '../pg';
import type { Importable, ImportStats, NeutralDoc } from '../import';
import { importActivityDocs } from './pg-import';

const TYPES: ReadonlySet<string> = new Set(USER_ACTIVITY_TYPES);
const MODES: ReadonlySet<string> = new Set(USER_LOGIN_MODES);
/** Timed by the latest the shared clock can be (`sessionEndNow`). Every other activity is timed by the store as it is written. */
const ENDING: ReadonlySet<string> = new Set(SESSION_INVALIDATING_ACTIVITIES);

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

export class PgActivityRepository implements ActivityRepository, Importable {
  /** The migration copy: see ./pg-import. */
  importBatch(
    collection: string,
    docs: NeutralDoc[],
    tx: Tx,
  ): Promise<ImportStats> {
    return importActivityDocs(kernelTx(tx), collection, docs);
  }
  /** The unit open here is joined by itself: see `writeForOrg`. */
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
      const endedAt = new Date(sessionEndNow());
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
        const write = (): Promise<void> => this.writeForOrg(rows, endedAt);
        try {
          if (org === own) await write();
          else
            await outsideUnit(() =>
              forEnumeratedOrg(org, 'activity.record', write),
            );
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
  private async writeForOrg(
    named: NewActivity[],
    endedAt: Date,
  ): Promise<void> {
    const times = named.map((e) =>
      ENDING.has(e.activityType) ? endedAt : null,
    );
    await inUnit(undefined, { write: true }, async (k) => {
      for (const e of named) assertOrg(k, e.orgId as string);
      const userIds = named.map((e) => {
        if (e.userId === undefined) return null;
        return oidOf(e.userId) ?? refuse('userId is not an id');
      });
      await k.query(
        `/* pipeshub:identity.activity_record */ INSERT INTO identity.user_activities
            (org_id, id, user_id, email, activity_type, login_mode, ip_address, created_at, updated_at)
            SELECT $1, u.id, u.user_id, u.email, u.activity_type, u.login_mode, u.ip_address, coalesce(u.ended_at, w.now), coalesce(u.ended_at, w.now)
              FROM unnest($2::text[], $3::text[], $4::text[], $5::text[], $6::text[], $7::text[], $8::timestamptz[]) AS u(id, user_id, email, activity_type, login_mode, ip_address, ended_at),
                   (SELECT date_trunc('milliseconds', clock_timestamp()) AS now) AS w`,
        [
          k.orgId,
          named.map(() => newObjectId()),
          userIds,
          named.map((e) => e.email?.toLowerCase() ?? null),
          named.map((e) => e.activityType),
          named.map((e) => e.loginMode ?? null),
          named.map((e) => e.ipAddress),
          times,
        ],
      );
      // After the commit of whichever unit this joined: a rolled-back write leaves no record for the Python services.
      k.afterCommit(() =>
        markSessionEndingActivities(
          // the marker keys use the ids as stored (lower case), the ones the Python services look up
          named.map((e, i) => ({
            ...e,
            userId: userIds[i] ?? e.userId,
            createdAt: times[i],
          })),
        ),
      );
    });
  }

  async pageOlderThan(
    orgId: string | null,
    q: { cutoff: Date; after?: string; limit: number },
  ): Promise<ActivityAgeRow[]> {
    if (orgId === null) return [];
    return asOrg(orgId, () =>
      inUnit(undefined, { write: false, fresh: true }, async (k) => {
        const { rows } = await k.query<{
          id: string;
          user_id: string | null;
          activity_type: string;
          is_deleted: boolean;
        }>(
          `/* pipeshub:identity.activity_page_older */ SELECT a.id, a.user_id, a.activity_type, a.is_deleted FROM identity.user_activities a
            WHERE a.org_id = $1 AND a.id > $2::text AND a.created_at < $3 ORDER BY a.id LIMIT $4`,
          [k.orgId, q.after ?? '', q.cutoff, q.limit],
        );
        return rows.map((r) => ({
          id: r.id,
          ...(r.user_id !== null ? { userId: r.user_id } : {}),
          activityType: r.activity_type,
          isDeleted: r.is_deleted,
        }));
      }),
    );
  }

  async newestLiveIds(
    orgId: string | null,
    keys: readonly ActivityKey[],
  ): Promise<string[]> {
    const wanted = keys.filter((key) => oidOf(key.userId) !== undefined);
    if (orgId === null || wanted.length === 0) return [];
    return asOrg(orgId, () =>
      inUnit(undefined, { write: false, fresh: true }, async (k) => {
        const { rows } = await k.query<{ id: string }>(
          `/* pipeshub:identity.activity_newest_live */ SELECT n.id FROM unnest($2::text[], $3::text[]) AS w(user_id, activity_type)
            CROSS JOIN LATERAL (SELECT a.id FROM identity.user_activities a
              WHERE a.org_id = $1 AND a.user_id = w.user_id AND a.activity_type = w.activity_type AND NOT a.is_deleted
              ORDER BY a.created_at DESC, a.id DESC LIMIT 1) n`,
          [
            k.orgId,
            wanted.map((w) => w.userId),
            wanted.map((w) => w.activityType),
          ],
        );
        return rows.map((r) => r.id);
      }),
    );
  }

  nextVanishedOrgId(): Promise<string | null> {
    return Promise.resolve(null);
  }

  /** None: the trigger hold_unaware_write writes the holds of an older release with its own statement. */
  nextOrgWithChanges(): Promise<string | null> {
    return Promise.resolve(null);
  }

  openChanges(): Promise<AccountChange[]> {
    return Promise.resolve([]);
  }

  noteChangesSettled(): Promise<void> {
    return Promise.resolve();
  }

  async deleteByIds(
    orgId: string | null,
    ids: readonly string[],
  ): Promise<number> {
    if (orgId === null || ids.length === 0) return 0;
    return asOrg(orgId, () =>
      inUnit(undefined, { write: true, fresh: true }, async (k) => {
        const { rowCount } = await k.query(
          '/* pipeshub:identity.activity_delete_ids */ DELETE FROM identity.user_activities WHERE org_id = $1 AND id = ANY($2::text[])',
          [k.orgId, [...ids]],
        );
        return rowCount ?? 0;
      }),
    );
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

  async listSessionEndingPage(
    orgId: string,
    since: Date,
    after: string | null,
    limit: number,
  ): Promise<SessionEndingPage> {
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      // Reached through the organisation prefix of user_activities_by_user: the rows read are this organisation's
      // session-ending entries, which the history trim keeps to the newest per person and type once they are old.
      const { rows } = await k.query<{
        user_id: string;
        activity_type: string;
        created_at: Date;
      }>(
        `/* pipeshub:identity.activity_session_ending_page */ SELECT DISTINCT ON (a.user_id) a.user_id, a.activity_type, a.created_at
           FROM identity.user_activities a
          WHERE a.org_id = $1 AND NOT a.is_deleted AND a.user_id IS NOT NULL AND a.activity_type = ANY($2::text[])
            AND a.created_at >= $3 AND ($4::text IS NULL OR a.user_id > $4::text)
          ORDER BY a.user_id, a.created_at DESC, a.id DESC LIMIT $5`,
        [k.orgId, [...SESSION_INVALIDATING_ACTIVITIES], since, after, limit],
      );
      return {
        rows: rows.map((r) => ({
          userId: r.user_id,
          activityType: r.activity_type,
          createdAt: r.created_at,
        })),
        next:
          rows.length === limit
            ? (rows[rows.length - 1]?.user_id ?? null)
            : null,
      };
    });
  }

  async latestSessionEnding(
    userId: string,
    orgId: string,
  ): Promise<ActivityDto | null> {
    return this.latest(userId, orgId, [...SESSION_INVALIDATING_ACTIVITIES]);
  }

  async lastActive(
    orgId: string,
    userIds: readonly string[],
  ): Promise<Array<{ userId: string; at: Date }>> {
    const ids = userIds.map(oidOf).filter((id) => id !== undefined);
    if (ids.length === 0) return [];
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{ user_id: string; at: Date }>(
        `/* pipeshub:identity.activity_last_active */ SELECT p.id AS user_id, max(a.created_at) AS at
           FROM unnest($2::text[]) AS p(id) CROSS JOIN unnest($3::text[]) AS t(type)
           CROSS JOIN LATERAL (SELECT a.created_at FROM identity.user_activities a
              WHERE a.org_id = $1 AND a.user_id = p.id AND NOT a.is_deleted AND a.activity_type = t.type
              ORDER BY a.created_at DESC, a.id DESC LIMIT 1) a
          GROUP BY p.id`,
        [k.orgId, ids, [...LAST_ACTIVE_ACTIVITIES]],
      );
      return rows.map((r) => ({ userId: r.user_id, at: r.at }));
    });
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
