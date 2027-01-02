/**
 * PostgreSQL implementation of the dashboard repository (`DOC_STORE=postgres`). Each change is one unit of work that starts by
 * locking the dashboard's row under a filter with the organisation, the owner and the state the caller saw, so whatever
 * else changes that dashboard comes before or after it. Row-level security holds every statement to the organisation.
 */
import { canonicalSha256 } from '../../utils/canonical-json';
import type { DashboardDefinition } from '../../../modules/dashboards/contract/reader';
import type { Importable, ImportStats, NeutralDoc } from '../import';
import { kernelTx } from '../pg';
import {
  assertOrg,
  fill,
  inUnit,
  likeEscape,
  newObjectId,
  oidOf,
  type KernelTx,
} from '../pg-util';
import type { Tx } from '../uow';
import {
  numbered,
  openDashboard,
  readable,
  storedPrincipals,
  titleOf,
  unconfirmed,
} from './definition';
import { importDashboardDocs } from './pg-import';
import {
  KEPT_HAND_OVERS,
  CREATE_TRIES,
  KEPT_VERSIONS,
  MAX_DASHBOARDS,
  MAX_SHARES,
  NO_PLACE_FOUND,
  STEP_SIZE,
  type DashboardDto,
  type DashboardPerson,
  type DashboardRepository,
  type DashboardSummary,
  type DashboardViewer,
  type ExpectedState,
  type HandedOver,
  type MadeDashboard,
  type NewDashboard,
  type OpenDashboard,
  type ShareChange,
  type SharingSummary,
  type Unconfirmed,
  type VersionSummary,
} from './types';

interface Row {
  id: string;
  org_id: string;
  owner_user_id: string;
  version: number;
  share_revision: number;
  next_tile: number;
  definition: unknown;
  saved_by: string | null;
  saved_at: Date;
  repeat_digest: string | null;
  created_at: Date;
  shares: { type: 'user'; id: string; by: string | null; at: string }[];
  sharing_stopped_by: string | null;
  sharing_stopped_at: Date | null;
  owned_since: Date | null;
}

/** The largest number a version can be here. */
const MAX_INT = 2_147_483_647;

/** The columns of `Row` from `dashboards.dashboards d`: the readers come in the same statement as the revision they belong to. */
const ROW = `d.*, COALESCE((SELECT jsonb_agg(jsonb_build_object('type', s.principal_type, 'id', s.principal_id, 'by', s.shared_by, 'at', s.shared_at) ORDER BY s.pos)
    FROM dashboards.dashboard_shares s WHERE s.org_id = d.org_id AND s.dashboard_id = d.id), '[]') AS shares,
    (SELECT h.at FROM dashboards.dashboard_hand_overs h WHERE h.org_id = d.org_id AND h.dashboard_id = d.id ORDER BY h.pos DESC LIMIT 1) AS owned_since`;

type SummaryRow = Pick<
  Row,
  'id' | 'owner_user_id' | 'version' | 'saved_at' | 'created_at'
> & {
  title: unknown;
  readers: number;
};

/** The columns of `SummaryRow` from `dashboards.dashboards d`: no definition, only its title. */
const SUMMARY = `d.id, d.owner_user_id, d.definition ->> 'title' AS title, d.version, d.saved_at, d.created_at,
  (SELECT count(*)::int FROM dashboards.dashboard_shares s WHERE s.org_id = d.org_id AND s.dashboard_id = d.id AND s.principal_id <> d.owner_user_id) AS readers`;

const summary = (r: SummaryRow): DashboardSummary => ({
  _id: r.id,
  ownerUserId: r.owner_user_id,
  title: titleOf(r.title),
  version: r.version,
  readers: r.readers,
  savedAt: r.saved_at,
  createdAt: r.created_at,
});

const NEVER_PENDING = 'this store writes no pending dashboard';

export class PgDashboardRepository implements DashboardRepository, Importable {
  /** The migration copy: see ./pg-import. */
  importBatch(
    collection: string,
    docs: NeutralDoc[],
    tx: Tx,
  ): Promise<ImportStats> {
    return importDashboardDocs(kernelTx(tx), collection, docs);
  }

  async create(
    input: NewDashboard,
    tx?: Tx,
  ): Promise<MadeDashboard | 'key-reused' | 'too-many'> {
    const owner = oidOf(input.owner.userId);
    if (!owner)
      throw new Error('the owner of a dashboard must be a valid user id');
    if (input.pending) throw new Error(NEVER_PENDING);
    const { data, nextTile } = numbered(input.definition, 1);
    const key = input.repeatKey ?? null;
    const digest = key === null ? null : canonicalSha256(data);
    const now = new Date();
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, input.owner.orgId);
      for (let left = CREATE_TRIES; left > 0; left -= 1) {
        // Everybody who makes the last one a person can have looks at the same place, and an index lets one of them have it.
        const made = await k.query<Row>(
          `/* pipeshub:dashboards.create */ INSERT INTO dashboards.dashboards
             (org_id, id, owner_user_id, version, share_revision, next_tile, definition, saved_by, saved_at, repeat_key, repeat_digest, created_at, place)
             SELECT $1, $2, $3::text, 1, 0, $4::int, $5::jsonb, $3::text, $6::timestamptz, $7, $8, $6::timestamptz,
                    (SELECT min(p.n) FROM generate_series(1, $9::int) AS p (n)
                     WHERE NOT EXISTS (SELECT 1 FROM dashboards.dashboards o WHERE o.org_id = $1 AND o.owner_user_id = $3::text AND o.place = p.n))
             WHERE (SELECT count(*) FROM dashboards.dashboards o WHERE o.org_id = $1 AND o.owner_user_id = $3::text) < $9::int
             ON CONFLICT DO NOTHING RETURNING *, '[]'::jsonb AS shares, NULL::timestamptz AS owned_since`,
          [
            k.orgId,
            newObjectId(),
            owner,
            nextTile,
            JSON.stringify(data),
            now,
            key,
            digest,
            MAX_DASHBOARDS,
          ],
        );
        if (made.rows[0]) return dto(made.rows[0]);
        const { rows } = await k.query<Row>(
          fill(
            '/* pipeshub:dashboards.by_repeat_key */ SELECT @{ROW} FROM dashboards.dashboards d WHERE d.org_id = $1 AND d.owner_user_id = $2 AND d.repeat_key = $3',
            { ROW },
          ),
          [k.orgId, owner, key],
        );
        if (rows[0])
          return rows[0].repeat_digest === digest
            ? { ...dto(rows[0]), repeated: true }
            : 'key-reused';
        if ((await countOf(k, owner)) >= MAX_DASHBOARDS) return 'too-many';
      }
      throw new Error(NO_PLACE_FOUND);
    });
  }

  /** A unit of work here holds what a new dashboard rests on, so none is ever pending. */
  settle(): Promise<never> {
    return Promise.reject(new Error(NEVER_PENDING));
  }

  async list(
    viewer: DashboardViewer,
    query: { skip: number; limit: number; search?: string },
  ): Promise<{ rows: DashboardSummary[]; total: number }> {
    const me = oidOf(viewer.userId);
    if (!me || !oidOf(viewer.orgId)) return { rows: [], total: 0 };
    const like = query.search ? `%${likeEscape(query.search)}%` : null;
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, viewer.orgId);
      const theirs = principalLists(viewer);
      const total = await k.query<{ n: number }>(
        fill(
          `/* pipeshub:dashboards.count */ SELECT count(*)::int AS n FROM dashboards.dashboards d
             WHERE d.org_id = $1 AND d.id IN (@{OPEN}) AND ($5::text IS NULL OR d.definition ->> 'title' ILIKE $5)`,
          { OPEN: OPEN_TO_VIEWER },
        ),
        [k.orgId, me, ...theirs, like],
      );
      const { rows } = await k.query<SummaryRow>(
        fill(
          `/* pipeshub:dashboards.list */ SELECT @{SUMMARY} FROM dashboards.dashboards d
           WHERE d.org_id = $1 AND d.id IN (@{OPEN}) AND ($5::text IS NULL OR d.definition ->> 'title' ILIKE $5)
           ORDER BY d.saved_at DESC, d.id DESC LIMIT $6 OFFSET $7`,
          { SUMMARY, OPEN: OPEN_TO_VIEWER },
        ),
        [k.orgId, me, ...theirs, like, query.limit, query.skip],
      );
      return { rows: rows.map(summary), total: total.rows[0]?.n ?? 0 };
    });
  }

  async findOpenableSummaries(
    viewer: DashboardViewer,
    ids: readonly string[],
  ): Promise<DashboardSummary[]> {
    const me = oidOf(viewer.userId);
    if (!me || !oidOf(viewer.orgId)) return [];
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, viewer.orgId);
      const { rows } = await k.query<SummaryRow>(
        fill(
          '/* pipeshub:dashboards.find_summaries */ SELECT @{SUMMARY} FROM dashboards.dashboards d WHERE d.org_id = $1 AND d.id = ANY($5::text[]) AND d.id IN (@{OPEN})',
          { SUMMARY, OPEN: OPEN_TO_VIEWER },
        ),
        [
          k.orgId,
          me,
          ...principalLists(viewer),
          ids.flatMap((id) => oidOf(id) ?? []),
        ],
      );
      return rows.map(summary);
    });
  }

  async findOpenable(
    viewer: DashboardViewer,
    id: string,
  ): Promise<OpenDashboard | null> {
    return forOwn(viewer, id, false, null, async (k, me, oid) => {
      const { rows } = await k.query<Row>(
        fill(
          `/* pipeshub:dashboards.find */ SELECT @{ROW} FROM dashboards.dashboards d
             WHERE d.org_id = $1 AND d.id = $5 AND (d.owner_user_id = $2 OR d.id IN (@{SHARED}))`,
          { ROW, SHARED: SHARED_WITH_VIEWER },
        ),
        [k.orgId, me, ...principalLists(viewer), oid],
      );
      return rows[0] ? openDashboard(dto(rows[0]), me) : null;
    });
  }

  async holdOpenable(
    viewer: DashboardViewer,
    id: string,
    tx?: Tx,
  ): Promise<number | null> {
    return forOwn(
      viewer,
      id,
      true,
      null,
      async (k, me, oid) => {
        // FOR SHARE: several copies do not wait for each other. By its id alone, and decided in the next statement: see `lock`.
        await k.query(
          '/* pipeshub:dashboards.hold_to_read */ SELECT id FROM dashboards.dashboards WHERE org_id = $1 AND id = $2 FOR SHARE',
          [k.orgId, oid],
        );
        const { rows } = await k.query<{ version: number }>(
          fill(
            `/* pipeshub:dashboards.open_version */ SELECT d.version FROM dashboards.dashboards d
             WHERE d.org_id = $1 AND d.id = $5 AND d.id IN (@{OPEN})`,
            { OPEN: OPEN_TO_VIEWER },
          ),
          [k.orgId, me, ...principalLists(viewer), oid],
        );
        return rows[0]?.version ?? null;
      },
      tx,
    );
  }

  async saveVersion(
    owner: DashboardPerson,
    id: string,
    expected: ExpectedState,
    definition: unknown,
    confirmed = false,
  ): Promise<DashboardDto | Unconfirmed | 'conflict' | null> {
    return forOwn(owner, id, true, null, async (k, me, oid) => {
      const held = await hold(k, me, oid, expected);
      if (typeof held !== 'object' || held === null) return held;
      const { data, nextTile } = numbered(definition, held.next_tile);
      if (!confirmed) {
        const ask = unconfirmed(
          held.definition,
          data,
          await readersOfOne(k, oid, me),
        );
        if (ask) return ask;
      }
      await k.query(
        `/* pipeshub:dashboards.keep_version */ INSERT INTO dashboards.dashboard_versions (org_id, dashboard_id, version, definition, saved_by, saved_at)
           SELECT org_id, id, version, definition, saved_by, saved_at FROM dashboards.dashboards WHERE org_id = $1 AND id = $2`,
        [k.orgId, oid],
      );
      await k.query(
        '/* pipeshub:dashboards.trim_versions */ DELETE FROM dashboards.dashboard_versions WHERE org_id = $1 AND dashboard_id = $2 AND version <= $3',
        [k.orgId, oid, expected.version - KEPT_VERSIONS],
      );
      const { rows } = await k.query<Row>(
        fill(
          `/* pipeshub:dashboards.save */ UPDATE dashboards.dashboards d
             SET version = version + 1, definition = $3::jsonb, next_tile = $4, saved_by = $5, saved_at = $6
             WHERE d.org_id = $1 AND d.id = $2 RETURNING @{ROW}`,
          { ROW },
        ),
        [k.orgId, oid, JSON.stringify(data), nextTile, me, new Date()],
      );
      return dto(rows[0] as Row);
    });
  }

  async setShares(
    owner: DashboardPerson,
    id: string,
    expected: ExpectedState,
    change: ShareChange,
    tx?: Tx,
  ): Promise<DashboardDto | 'conflict' | 'too-many' | null> {
    return forOwn(
      owner,
      id,
      true,
      null,
      async (k, me, oid) => {
        const held = await hold(k, me, oid, expected);
        if (typeof held !== 'object' || held === null) return held;
        const { rows } = await k.query<{ id: string }>(
          '/* pipeshub:dashboards.readers */ SELECT principal_id AS id FROM dashboards.dashboard_shares WHERE org_id = $1 AND dashboard_id = $2',
          [k.orgId, oid],
        );
        const there = rows.map((r) => r.id);
        const gone = principals(change.remove);
        const kept = there.filter((p) => !gone.includes(p));
        const added = principals(change.add).filter(
          (p) => !kept.includes(p) && p !== me,
        );
        // An owner who read it before keeps their row and is no reader now. Taking somebody off is never too many.
        if (
          added.length > 0 &&
          kept.filter((p) => p !== me).length + added.length > MAX_SHARES
        )
          return 'too-many';
        await k.query(
          `/* pipeshub:dashboards.unshare */ DELETE FROM dashboards.dashboard_shares
           WHERE org_id = $1 AND dashboard_id = $2 AND principal_type = 'user' AND principal_id = ANY($3::text[])`,
          [k.orgId, oid, gone],
        );
        await k.query(
          `/* pipeshub:dashboards.share */ INSERT INTO dashboards.dashboard_shares (org_id, dashboard_id, principal_type, principal_id, shared_by, shared_at, share_id, pos)
           SELECT $1, $2::text, 'user', p.id, $4, $5, $6, p.n + COALESCE((SELECT max(s.pos) FROM dashboards.dashboard_shares s WHERE s.org_id = $1 AND s.dashboard_id = $2::text), 0)
           FROM unnest($3::text[]) WITH ORDINALITY AS p (id, n)`,
          [k.orgId, oid, added, me, new Date(), change.shareId ?? null],
        );
        return dto(
          await raiseShareRevision(k, oid, added.length > 0 ? null : undefined),
        );
      },
      tx,
    );
  }

  async unshareAll(
    orgId: string,
    id: string,
    by: string,
  ): Promise<{ ownerUserId: string; readers: number } | null> {
    const [oid, admin] = [oidOf(id), oidOf(by)];
    if (!oid || !admin || !oidOf(orgId)) return null;
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      // The dashboard first, as every other change does, so that a change of readers under way is before or after this.
      await lock(k, [oid]);
      const { rows } = await k.query<{ owner_user_id: string }>(
        '/* pipeshub:dashboards.owner */ SELECT owner_user_id FROM dashboards.dashboards WHERE org_id = $1 AND id = $2',
        [k.orgId, oid],
      );
      const ownerUserId = rows[0]?.owner_user_id;
      const readers = ownerUserId ? await readersOfOne(k, oid, ownerUserId) : 0;
      if (!ownerUserId || readers === 0) return null;
      await k.query(
        '/* pipeshub:dashboards.unshare_all */ DELETE FROM dashboards.dashboard_shares WHERE org_id = $1 AND dashboard_id = $2',
        [k.orgId, oid],
      );
      await raiseShareRevision(k, oid, admin);
      return { ownerUserId, readers };
    });
  }

  async takeBackShare(
    orgId: string,
    id: string,
    what: { shareId: string; gone: readonly string[] },
  ): Promise<void> {
    const oid = oidOf(id);
    if (!oid || !oidOf(orgId)) return;
    await inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      await lock(k, [oid]);
      const { rowCount } = await k.query(
        `/* pipeshub:dashboards.take_back_share */ DELETE FROM dashboards.dashboard_shares s
         WHERE s.org_id = $1 AND s.dashboard_id = $2 AND s.principal_type = 'user' AND (s.principal_id = ANY($3::text[]) OR s.share_id = $4)`,
        [k.orgId, oid, what.gone.map((p) => p.toLowerCase()), what.shareId],
      );
      if (rowCount) await raiseShareRevision(k, oid);
    });
  }

  async listShared(
    orgId: string,
    userId: string,
    query: { skip: number; limit: number },
  ): Promise<{ rows: SharingSummary[]; total: number }> {
    const owner = oidOf(userId);
    if (!owner || !oidOf(orgId)) return { rows: [], total: 0 };
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const total = await k.query<{ n: number }>(
        `/* pipeshub:dashboards.count_shared */ SELECT count(DISTINCT d.id)::int AS n
           FROM dashboards.dashboards d JOIN dashboards.dashboard_shares s ON s.org_id = d.org_id AND s.dashboard_id = d.id
           WHERE d.org_id = $1 AND d.owner_user_id = $2 AND s.principal_id <> $2`,
        [k.orgId, owner],
      );
      const { rows } = await k.query<{
        id: string;
        readers: number;
        changed_at: Date;
      }>(
        `/* pipeshub:dashboards.list_shared */ SELECT d.id, count(*)::int AS readers, d.shares_changed_at AS changed_at
           FROM dashboards.dashboards d JOIN dashboards.dashboard_shares s ON s.org_id = d.org_id AND s.dashboard_id = d.id
           WHERE d.org_id = $1 AND d.owner_user_id = $2 AND s.principal_id <> $2
           GROUP BY d.org_id, d.id ORDER BY changed_at DESC, d.id DESC LIMIT $3 OFFSET $4`,
        [k.orgId, owner, query.limit, query.skip],
      );
      return {
        rows: rows.map((r) => ({
          _id: r.id,
          ownerUserId: owner,
          readers: r.readers,
          changedAt: r.changed_at,
        })),
        total: total.rows[0]?.n ?? 0,
      };
    });
  }

  async history(owner: DashboardPerson, id: string): Promise<VersionSummary[]> {
    return forOwn(owner, id, false, [], async (k, me, oid) => {
      const { rows } = await k.query<{
        version: number;
        title: unknown;
        saved_by: string | null;
        saved_at: Date;
      }>(
        `/* pipeshub:dashboards.history */ WITH mine AS
             (SELECT * FROM dashboards.dashboards WHERE org_id = $1 AND id = $2 AND owner_user_id = $3)
           SELECT version, definition ->> 'title' AS title, saved_by, saved_at FROM mine
           UNION ALL
           SELECT v.version, v.definition ->> 'title', v.saved_by, v.saved_at
             FROM dashboards.dashboard_versions v JOIN mine ON v.org_id = mine.org_id AND v.dashboard_id = mine.id
           ORDER BY version DESC`,
        [k.orgId, oid, me],
      );
      return rows.map((v) => ({
        version: v.version,
        title: titleOf(v.title),
        savedBy: v.saved_by,
        savedAt: v.saved_at,
      }));
    });
  }

  async findVersion(
    owner: DashboardPerson,
    id: string,
    version: number,
  ): Promise<DashboardDefinition | null> {
    if (!Number.isInteger(version) || Math.abs(version) > MAX_INT) return null;
    return forOwn(owner, id, false, null, async (k, me, oid) => {
      const { rows } = await k.query<{ definition: unknown }>(
        `/* pipeshub:dashboards.find_version */ SELECT CASE WHEN d.version = $4 THEN d.definition ELSE v.definition END AS definition
           FROM dashboards.dashboards d
           LEFT JOIN dashboards.dashboard_versions v ON v.org_id = d.org_id AND v.dashboard_id = d.id AND v.version = $4
           WHERE d.org_id = $1 AND d.id = $2 AND d.owner_user_id = $3 AND (d.version = $4 OR v.version IS NOT NULL)`,
        [k.orgId, oid, me, version],
      );
      return rows[0] ? readable(rows[0].definition) : null;
    });
  }

  async remove(owner: DashboardPerson, id: string): Promise<boolean> {
    return forOwn(owner, id, true, false, async (k, me, oid) => {
      const { rowCount } = await k.query(
        '/* pipeshub:dashboards.remove */ DELETE FROM dashboards.dashboards WHERE org_id = $1 AND id = $2 AND owner_user_id = $3',
        [k.orgId, oid, me],
      );
      return rowCount === 1;
    });
  }

  async readersOf(orgId: string, userId: string): Promise<string[]> {
    const owner = oidOf(userId);
    if (!owner || !oidOf(orgId)) return [];
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{ id: string }>(
        `/* pipeshub:dashboards.readers_of */ SELECT DISTINCT s.principal_id AS id
           FROM dashboards.dashboards d JOIN dashboards.dashboard_shares s ON s.org_id = d.org_id AND s.dashboard_id = d.id
           WHERE d.org_id = $1 AND d.owner_user_id = $2 AND s.principal_id <> $2`,
        [k.orgId, owner],
      );
      return rows.map((r) => r.id);
    });
  }

  async handOver(
    orgId: string,
    from: string,
    heir: string,
    which: HandedOver,
    tx?: Tx,
  ): Promise<number> {
    const [giver, taker] = [oidOf(from), oidOf(heir)];
    if (!giver || !taker || giver === taker) return 0;
    const readBy =
      which === 'all' ? null : which.readBy.flatMap((id) => oidOf(id) ?? []);
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      return step(k, HANDED_OVER, [giver, readBy], async (held) => {
        // The key and the place belong to the person who made it: the heir may have used both themselves.
        const { rows } = await k.query<{ id: string }>(
          fill(
            `/* pipeshub:dashboards.hand_over */ UPDATE dashboards.dashboards d SET owner_user_id = $5, repeat_key = NULL, repeat_digest = NULL, place = NULL
           WHERE d.org_id = $1 AND d.id = ANY($4::text[]) AND @{WHERE} RETURNING d.id`,
            { WHERE: HANDED_OVER },
          ),
          [k.orgId, giver, readBy, held, taker],
        );
        const moved = rows.map((r) => r.id);
        await cutHistory(k, moved);
        await k.query(
          `/* pipeshub:dashboards.remember_hand_over */ INSERT INTO dashboards.dashboard_hand_overs (org_id, dashboard_id, pos, user_id, at)
           SELECT $1, m.id, COALESCE((SELECT max(h.pos) FROM dashboards.dashboard_hand_overs h WHERE h.org_id = $1 AND h.dashboard_id = m.id), 0) + 1, $3, $4
           FROM unnest($2::text[]) AS m (id)`,
          [k.orgId, moved, giver, new Date()],
        );
        await k.query(
          `/* pipeshub:dashboards.trim_hand_overs */ DELETE FROM dashboards.dashboard_hand_overs h
           USING (SELECT dashboard_id, pos, row_number() OVER (PARTITION BY dashboard_id ORDER BY pos DESC) AS n
                  FROM dashboards.dashboard_hand_overs WHERE org_id = $1 AND dashboard_id = ANY($2::text[])) old
           WHERE h.org_id = $1 AND h.dashboard_id = old.dashboard_id AND h.pos = old.pos AND old.n > $3`,
          [k.orgId, moved, KEPT_HAND_OVERS],
        );
        return moved.length;
      });
    });
  }

  async giveBack(orgId: string, to: string, tx?: Tx): Promise<number> {
    const person = oidOf(to);
    if (!person) return 0;
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      return step(k, REMEMBERS, [person], async (held) => {
        // Read again under the lock: a restore of an earlier owner may have come first, and then this entry is gone.
        const { rows } = await k.query<{ id: string }>(
          `/* pipeshub:dashboards.forget_hand_overs */ DELETE FROM dashboards.dashboard_hand_overs h
           USING (SELECT dashboard_id, min(pos) AS pos FROM dashboards.dashboard_hand_overs
                  WHERE org_id = $1 AND user_id = $2 AND dashboard_id = ANY($3::text[]) GROUP BY dashboard_id) mine
           WHERE h.org_id = $1 AND h.dashboard_id = mine.dashboard_id AND h.pos >= mine.pos
           RETURNING h.dashboard_id AS id`,
          [k.orgId, person, held],
        );
        const back = [...new Set(rows.map((r) => r.id))];
        await k.query(
          `/* pipeshub:dashboards.give_back */ UPDATE dashboards.dashboards SET owner_user_id = $2, repeat_key = NULL, repeat_digest = NULL, place = NULL
           WHERE org_id = $1 AND id = ANY($3::text[])`,
          [k.orgId, person, back],
        );
        await cutHistory(k, back);
        return back.length;
      });
    });
  }

  async erasePerson(
    orgId: string,
    userId: string,
    signal?: AbortSignal,
  ): Promise<number> {
    const person = oidOf(userId);
    if (!person) return 0;
    signal?.throwIfAborted();
    const eraseOwned = (): Promise<number> =>
      unitOf(orgId, true, (k) =>
        step(k, 'd.owner_user_id = $2', [person], async (held) => {
          const { rowCount } = await k.query(
            '/* pipeshub:dashboards.erase_owned */ DELETE FROM dashboards.dashboards WHERE org_id = $1 AND id = ANY($3::text[]) AND owner_user_id = $2',
            [k.orgId, person, held],
          );
          return rowCount ?? 0;
        }),
      );
    let done = 0;
    for (let n = await eraseOwned(); n > 0; n = await eraseOwned()) {
      done += n;
      signal?.throwIfAborted();
    }
    return done + (await this.forgetPerson(orgId, userId, signal));
  }

  async forgetPerson(
    orgId: string,
    userId: string,
    signal?: AbortSignal,
  ): Promise<number> {
    const person = oidOf(userId);
    if (!person) return 0;
    let done = 0;
    const named = await unitOf(orgId, false, (k) =>
      idsOf(k, NAMES, [person], null),
    );
    for (let at = 0; at < named.length; at += STEP_SIZE) {
      signal?.throwIfAborted();
      const ids = named.slice(at, at + STEP_SIZE);
      done += await unitOf(orgId, true, async (k) => {
        // Looked at again once they are held, all of them: a save under way moves the person's id to an earlier version, and an
        // unshare takes it off, so that nothing is left to change and the owner's page is not out of date for it.
        await lock(k, ids);
        const still = await idsOf(
          k,
          `d.id = ANY($3::text[]) AND ${NAMES}`,
          [person, ids],
          null,
        );
        if (still.length > 0)
          for (const statement of FORGET_PERSON)
            await k.query(statement, [k.orgId, person, still]);
        return still.length;
      });
    }
    return done;
  }
}

/** What stands for the viewer, as the parameters `$3` (types) and `$4` (ids). */
const principalLists = ({
  principals = [],
}: DashboardViewer): [string[], string[]] => {
  const stored = storedPrincipals(principals);
  return [stored.map((p) => p.type), stored.map((p) => p.id)];
};

/** The ids of the dashboards shared with one of the principals `$3` (types) and `$4` (ids). */
const SHARED_WITH_VIEWER = `SELECT s.dashboard_id::text FROM dashboards.dashboard_shares s
  JOIN unnest($3::text[], $4::text[]) AS p (type, id) ON s.principal_type = p.type AND s.principal_id = p.id WHERE s.org_id = $1`;

/** And of those the person `$2` owns. */
const OPEN_TO_VIEWER = `SELECT o.id::text FROM dashboards.dashboards o WHERE o.org_id = $1 AND o.owner_user_id = $2 UNION ${SHARED_WITH_VIEWER}`;

/** One step in a unit of its own, for this organisation. */
const unitOf = <T>(
  orgId: string,
  write: boolean,
  fn: (k: KernelTx) => Promise<T>,
): Promise<T> =>
  inUnit(undefined, { write }, (k) => {
    assertOrg(k, orgId);
    return fn(k);
  });

/** The dashboard `d` remembers a hand-over by the person `$2`. */
const REMEMBERS =
  'EXISTS (SELECT 1 FROM dashboards.dashboard_hand_overs h WHERE h.org_id = $1 AND h.dashboard_id = d.id AND h.user_id = $2)';

/** The dashboard `d` is one of the person `$2`, and one of the people `$3` reads it besides them; anybody or nobody when `$3` is null. */
const HANDED_OVER = `d.owner_user_id = $2
  AND ($3::text[] IS NULL OR EXISTS (SELECT 1 FROM dashboards.dashboard_shares s
         WHERE s.org_id = $1 AND s.dashboard_id = d.id AND s.principal_id = ANY($3::text[]) AND s.principal_id <> $2))`;

/** The dashboard `d` names the person `$2` anywhere but as its owner. */
const NAMES = `(d.saved_by = $2 OR d.sharing_stopped_by = $2 OR ${REMEMBERS}
  OR EXISTS (SELECT 1 FROM dashboards.dashboard_versions v WHERE v.org_id = $1 AND v.dashboard_id = d.id AND v.saved_by = $2)
  OR EXISTS (SELECT 1 FROM dashboards.dashboard_shares s WHERE s.org_id = $1 AND s.dashboard_id = d.id AND $2 IN (s.principal_id, s.shared_by)))`;

/** Takes the person `$2` out of the dashboards `$3`; one statement for each place that can name them besides the owner. */
const FORGET_PERSON = [
  `/* pipeshub:dashboards.erase_author */ UPDATE dashboards.dashboards SET share_revision = share_revision + 1, saved_by = NULLIF(saved_by::text, $2),
       sharing_stopped_by = NULLIF(sharing_stopped_by::text, $2),
       shares_changed_at = CASE WHEN EXISTS (SELECT 1 FROM dashboards.dashboard_shares s
         WHERE s.org_id = $1 AND s.dashboard_id = dashboards.id AND s.principal_id = $2) THEN now() ELSE shares_changed_at END
     WHERE org_id = $1 AND id = ANY($3::text[])`,
  '/* pipeshub:dashboards.erase_version_author */ UPDATE dashboards.dashboard_versions SET saved_by = NULL WHERE org_id = $1 AND dashboard_id = ANY($3::text[]) AND saved_by = $2',
  '/* pipeshub:dashboards.erase_reader */ DELETE FROM dashboards.dashboard_shares WHERE org_id = $1 AND dashboard_id = ANY($3::text[]) AND principal_id = $2',
  '/* pipeshub:dashboards.erase_sharer */ UPDATE dashboards.dashboard_shares SET shared_by = NULL WHERE org_id = $1 AND dashboard_id = ANY($3::text[]) AND shared_by = $2',
  // The time stays: since then its owner has it, which readers are told.
  '/* pipeshub:dashboards.erase_hand_over */ UPDATE dashboards.dashboard_hand_overs SET user_id = NULL WHERE org_id = $1 AND dashboard_id = ANY($3::text[]) AND user_id = $2',
];

/** The dashboards `d` that meet `where` (its first own parameter is `$2`), the first `limit` of them; it waits for nobody. */
async function idsOf(
  k: KernelTx,
  where: string,
  params: unknown[],
  limit: number | null,
): Promise<string[]> {
  const { rows } = await k.query<{ id: string }>(
    fill(
      `/* pipeshub:dashboards.ids_of */ SELECT d.id FROM dashboards.dashboards d WHERE d.org_id = $1 AND @{WHERE} ORDER BY d.id LIMIT @{LIMIT}`,
      { WHERE: where, LIMIT: `$${String(params.length + 2)}::int` },
    ),
    [k.orgId, ...params, limit],
  );
  return rows.map((r) => r.id);
}

/**
 * Locks dashboards by their ids alone, in one order. A statement that waits for a lock checks its condition again on the new row
 * but reads every other table as it was before: with a condition here, a dashboard could drop out of the list because of a row it
 * cannot see. So whoever changes many chooses them first, locks them all, and decides in the next statement, which does not find
 * one that was deleted since it was chosen.
 */
async function lock(k: KernelTx, ids: string[]): Promise<void> {
  await k.query(
    '/* pipeshub:dashboards.lock */ SELECT d.id FROM dashboards.dashboards d WHERE d.org_id = $1 AND d.id = ANY($2::text[]) ORDER BY d.id FOR UPDATE',
    [k.orgId, ids],
  );
}

/**
 * One step of a change of many: `change` gets at most `STEP_SIZE` locked dashboards that met `where` and says how many it changed.
 * 0 when none is left; when somebody else changed all of them meanwhile, it looks again.
 */
async function step(
  k: KernelTx,
  where: string,
  params: unknown[],
  change: (held: string[]) => Promise<number>,
): Promise<number> {
  for (;;) {
    const ids = await idsOf(k, where, params, STEP_SIZE);
    if (ids.length === 0) return 0;
    await lock(k, ids);
    const changed = await change(ids);
    if (changed > 0) return changed;
  }
}

async function countOf(k: KernelTx, owner: string): Promise<number> {
  const { rows } = await k.query<{ n: number }>(
    '/* pipeshub:dashboards.count_own */ SELECT count(*)::int AS n FROM dashboards.dashboards WHERE org_id = $1 AND owner_user_id = $2',
    [k.orgId, owner],
  );
  return rows[0]?.n ?? 0;
}

/** Runs `fn` for a dashboard the person may have; `none` when an id is no id. */
async function forOwn<T>(
  person: DashboardPerson,
  id: string,
  write: boolean,
  none: T,
  fn: (k: KernelTx, me: string, oid: string) => Promise<T>,
  tx?: Tx,
): Promise<T> {
  const me = oidOf(person.userId);
  const oid = oidOf(id);
  if (!me || !oid || !oidOf(person.orgId)) return none;
  return inUnit(tx, { write }, (k) => {
    assertOrg(k, person.orgId);
    return fn(k, me, oid);
  });
}

/** Locks the person's dashboard while it is what the caller saw; `conflict` when it has changed, null when it is not theirs. */
async function hold(
  k: KernelTx,
  me: string,
  id: string,
  expected: ExpectedState,
): Promise<Pick<Row, 'next_tile' | 'definition'> | 'conflict' | null> {
  const { rows } = await k.query<
    Pick<Row, 'version' | 'share_revision' | 'next_tile' | 'definition'>
  >(
    `/* pipeshub:dashboards.hold */ SELECT version, share_revision, next_tile, definition FROM dashboards.dashboards
       WHERE org_id = $1 AND id = $2 AND owner_user_id = $3 FOR UPDATE`,
    [k.orgId, id, me],
  );
  const now = rows[0];
  if (!now) return null;
  return now.version === expected.version &&
    now.share_revision === expected.shareRevision
    ? now
    : 'conflict';
}

/**
 * After a change of who reads it. `stopped`: who took every reader off; null when it is shared again, so that nobody has; left
 * out, that stays as it is.
 */
async function raiseShareRevision(
  k: KernelTx,
  id: string,
  stopped?: string | null,
): Promise<Row> {
  const { rows } = await k.query<Row>(
    fill(
      `/* pipeshub:dashboards.raise_share_revision */ UPDATE dashboards.dashboards d
         SET share_revision = share_revision + 1, shares_changed_at = $3,
             sharing_stopped_by = CASE WHEN $4 THEN sharing_stopped_by ELSE $5::text END,
             sharing_stopped_at = CASE WHEN $4 THEN sharing_stopped_at WHEN $5::text IS NOT NULL THEN $3::timestamptz END
         WHERE d.org_id = $1 AND d.id = $2 RETURNING @{ROW}`,
      { ROW },
    ),
    [k.orgId, id, new Date(), stopped === undefined, stopped ?? null],
  );
  return rows[0] as Row;
}

/** How many people besides the owner read one dashboard. The caller holds its lock, taken by an earlier statement. */
async function readersOfOne(
  k: KernelTx,
  id: string,
  owner: string,
): Promise<number> {
  const { rows } = await k.query<{ n: number }>(
    '/* pipeshub:dashboards.count_readers */ SELECT count(*)::int AS n FROM dashboards.dashboard_shares WHERE org_id = $1 AND dashboard_id = $2 AND principal_id <> $3',
    [k.orgId, id, owner],
  );
  return rows[0]?.n ?? 0;
}

/** A person who takes a dashboard over gets the current version only. */
async function cutHistory(k: KernelTx, ids: string[]): Promise<void> {
  await k.query(
    '/* pipeshub:dashboards.cut_history */ DELETE FROM dashboards.dashboard_versions WHERE org_id = $1 AND dashboard_id = ANY($2::text[])',
    [k.orgId, ids],
  );
}

const dto = (r: Row): DashboardDto => ({
  _id: r.id,
  orgId: r.org_id,
  ownerUserId: r.owner_user_id,
  version: r.version,
  shareRevision: r.share_revision,
  definition: readable(r.definition),
  shares: r.shares.map((s) => ({
    principal: { type: s.type, id: s.id },
    sharedBy: s.by,
    sharedAt: new Date(s.at),
  })),
  sharingStopped: r.sharing_stopped_at
    ? { by: r.sharing_stopped_by, at: r.sharing_stopped_at }
    : null,
  ownedSince: r.owned_since,
  savedBy: r.saved_by,
  savedAt: r.saved_at,
  createdAt: r.created_at,
});

/** The ids of a change, in stored form; one that is no id is nobody. */
const principals = (list: ShareChange['add']): string[] => [
  ...new Set((list ?? []).flatMap((p) => oidOf(p.id) ?? [])),
];
