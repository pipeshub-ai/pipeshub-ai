/**
 * PostgreSQL implementation of the org erase (`DOC_STORE=postgres`). The deleted organisations not erased yet are listed by
 * the vetted `identity.deleted_orgs()`; the record and its erase progress (`identity.orgs.deleted_at`, `erase`) are written in the
 * organisation's own unit. The rows to remove are those of the tables `ORG_TABLES` lists as erased; the catalog names the
 * tables, and one that list does not classify stops the erase. Each goes in batches, as the organisation (the node role)
 * where that role may delete, else as the jobs role.
 */
import { withJobsUow, type Tx as PgKernelTx } from '../../db';
import { orgContextStorage, system } from '../../context/orgContext';
import { FIRST_PARTY_DEVICE_CLIENT_ID } from '../../../modules/oauth_provider/constants/constants';
import { asOrg, fill, inPreOrgUnit, inUnit } from '../pg-util';
import type {
  DeletedOrg,
  OrgEraseProgress,
  OrgEraseRepository,
  OrgEraseTrack,
  OrgZeroCheck,
  TombstoneField,
} from './types';

/** Rows per delete statement (the `LIMIT` in DELETE_ROWS and DELETE_NAMING). */
const BATCH = 5_000;
/** Removed organisations per read of `identity.deleted_orgs` (its cap); erased ones are not listed, so pages hold only work. */
const DELETED_ORGS_PAGE = 10_000;

/** The schemas the document store owns. The graph, vector and kg schemas are the connectors service's to erase. */
export const DOC_SCHEMAS = [
  'identity',
  'oauth',
  'content',
  'conversation',
  'dashboards',
  'integrations',
  'harness',
  'platform',
];

const erased = (schema: string, tables: string): Array<[string, 'erase']> =>
  tables
    .split(/\s+/)
    .filter(Boolean)
    .map((t) => [`${schema}.${t}`, 'erase']);

/**
 * Every table of the document store's schemas with an `org_id`, and what the erase does with an organisation's rows: removes
 * them, or keeps them and why. A table not listed here stops the erase (`tables()`), and a test reads the schema surface
 * so a new table fails until it is listed.
 */
export const ORG_TABLES: Readonly<Record<string, 'erase' | { keep: string }>> =
  Object.fromEntries<'erase' | { keep: string }>([
    ...erased('content', 'documents project_members projects prompts'),
    ...erased(
      'conversation',
      'answer_closures chat_messages chat_session_members chat_sessions citation_verifications citations redacted_records semantic_search_members semantic_searches',
    ),
    ...erased(
      'dashboards',
      'dashboard_hand_overs dashboard_shares dashboard_versions dashboards item_pins',
    ),
    ...erased(
      'harness',
      `admission_quotas admission_receipts agent_erasures audit_anchors audit_chain_checks audit_heads audit_pending audit_records
     budget_accounts budget_reservations command_receipts cp_bindings cp_capability_ledger cp_catalog_items cp_grants
     cp_installation_history cp_installations cp_migration_ledger cp_org_heads cp_policy_history cp_policy_layers data_keys
     engine_signins erasure_backfill_items erasure_backfill_markers inbox_preferences journal_payloads journal_record_refs memories memory_cited_records memory_index_feed memory_part_holders memory_parts memory_tombstones next_runs
     personal_choices principal_erasures run_end_notices run_events run_watchers runs sandbox_snapshots schedule_counters
     schedule_firings schedules session_counters session_erasures session_events session_forks stream_counters workspace_heads
     workspace_keys workspace_manifests workspace_writers`,
    ),
    ...erased(
      'identity',
      `org_auth_config org_logos session_families slug_counters used_addresses used_reset_links user_activities user_credentials user_group_members
     user_groups user_pictures users`,
    ),
    ...erased('integrations', 'slack_threads slack_user_links'),
    ...erased(
      'oauth',
      `access_tokens agent_call_events agent_registrations apps authorization_codes delegation_events device_authorizations
     refresh_tokens service_account_delegations`,
    ),
    ...erased(
      'platform',
      'connectors_config consumer_inbox mail_log notifications outbox',
    ),
    [
      'identity.orgs',
      {
        keep: 'the tombstone: the erase progress and the removed answer hang on it (`markChecked` scrubs it)',
      },
    ],
    [
      'conversation.session_members',
      {
        keep: 'a view over `chat_session_members`, which is erased: it holds no rows of its own (the erase lists tables only)',
      },
    ],
    [
      'identity.org_slugs',
      {
        keep: 'global: only its two vetted claims write it and no service role reaches it; the slug stays with the tombstone',
      },
    ],
    [
      'platform.docstore_keymap',
      {
        keep: 'move tooling: written and removed by docstore-migrate only, no runtime role reads it',
      },
    ],
    [
      'platform.docstore_changes',
      {
        keep:
          'the change log names rows by id only; a reverse follower still running needs the delete rows the erase writes, or a ' +
          'rollback to MongoDB would bring the organisation back. The follower and the TTL sweeper trim it',
      },
    ],
  ]);

/** Rows other organisations use: the instance clients, stored in whichever organisation first needed them. */
const SHARED: Readonly<Record<string, { sql: string; params: unknown[] }>> = {
  'oauth.apps': {
    sql: 'NOT (x.is_dynamic OR x.client_id = $2)',
    params: [FIRST_PARTY_DEVICE_CLIENT_ID],
  },
};

/** Rows other organisations hold that name this one, removed as the jobs role: agent registrations its people approved. */
const NAMING: ReadonlyArray<{ kind: string; from: string; where: string }> = [
  {
    kind: 'oauthAgentRegistrationClaimed',
    from: 'oauth.agent_registrations',
    where: 'x.claimed_org_id = $1 AND x.org_id <> $1',
  },
];

const COLUMN: Record<TombstoneField, string> = {
  contactEmail: "contact_email = ''",
  phoneNumber: 'phone_number = NULL',
  permanentAddress: 'permanent_address = NULL',
};

/** Merges the set fields into the track's progress, drops the unset ones and adds one to the counter `$5` names, if any; `@{SCRUB}` clears contact columns. */
const WRITE_PROGRESS = `/* pipeshub:identity.org_erase_progress_write */ WITH m AS (SELECT (COALESCE(o.erase #> $2::text[], '{}'::jsonb) - $4::text[]) || $3::jsonb
              || CASE WHEN $5::text IS NOT NULL THEN jsonb_build_object($5::text, COALESCE((o.erase #>> ($2::text[] || $5::text))::int, 0) + 1)
                 ELSE '{}'::jsonb END AS p FROM identity.orgs o WHERE o.org_id = $1)
          UPDATE identity.orgs o SET erase = CASE WHEN cardinality($2::text[]) = 0 THEN m.p ELSE jsonb_set(COALESCE(o.erase, '{}'::jsonb), $2::text[], m.p) END
            @{SCRUB}
          FROM m WHERE o.org_id = $1`;

// `@{T}` is a table named by the catalog (quoted) and `@{W}` a fixed condition from this file: no caller value reaches either.
const DELETE_ROWS = `/* pipeshub:platform.org_erase_delete */ DELETE FROM @{T} x WHERE x.org_id = $1 AND (x.tableoid, x.ctid) IN
  (SELECT x.tableoid, x.ctid FROM @{T} x WHERE @{W} LIMIT 5000)`;
const COUNT_ROWS =
  '/* pipeshub:platform.org_erase_count */ SELECT count(*)::int AS n FROM @{T} x WHERE @{W}';
const DELETE_NAMING = `/* pipeshub:platform.org_erase_delete_naming */ DELETE FROM @{T} x WHERE (x.tableoid, x.ctid) IN
  (SELECT x.tableoid, x.ctid FROM @{T} x WHERE @{W} LIMIT 5000)`;
const COUNT_NAMING =
  '/* pipeshub:platform.org_erase_count_naming */ SELECT count(*)::int AS n FROM @{T} x WHERE @{W}';

interface OrgTable {
  kind: string;
  sql: string;
  /** The node role may delete from it; otherwise it is the jobs role's. */
  asOrg: boolean;
}

const ident = (s: string): string => `"${s.replace(/"/g, '""')}"`;

// `identity.used_addresses` is last: the trigger `erased_before_noted` writes into it while the rows of `identity.users` go.
async function orgTables(
  k: PgKernelTx,
): Promise<Array<{ kind: string; sql: string; canDelete: boolean }>> {
  const { rows } = await k.query<{
    schema: string;
    name: string;
    can_delete: boolean;
  }>(
    `/* pipeshub:platform.org_erase_tables */ SELECT n.nspname AS schema, c.relname AS name, has_table_privilege(c.oid, 'DELETE') AS can_delete
       FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
      WHERE c.relkind IN ('r', 'p') AND NOT c.relispartition AND n.nspname = ANY($1::text[])
        AND EXISTS (SELECT 1 FROM pg_catalog.pg_attribute a WHERE a.attrelid = c.oid AND a.attname = 'org_id' AND NOT a.attisdropped)
      ORDER BY (n.nspname = 'identity' AND c.relname = 'used_addresses'), 1, 2`,
    [DOC_SCHEMAS],
  );
  const tables = rows.map((r) => ({
    kind: `${r.schema}.${r.name}`,
    sql: `${ident(r.schema)}.${ident(r.name)}`,
    canDelete: r.can_delete,
  }));
  const unlisted = tables
    .filter((t) => !(t.kind in ORG_TABLES))
    .map((t) => t.kind);
  if (unlisted.length)
    throw new Error(
      `the org erase does not know whether to remove the rows of ${unlisted.join(', ')}`,
    );
  return tables.filter((t) => ORG_TABLES[t.kind] === 'erase');
}

/** Retained kinds name tables of `ORG_TABLES`; another name (a MongoDB model's) would silently retain nothing. */
function assertKnownKinds(retained: ReadonlySet<string>): void {
  const unknown = [...retained].filter((kind) => !(kind in ORG_TABLES));
  if (unknown.length)
    throw new Error(
      `retained kinds that name no document-store table: ${unknown.join(', ')}`,
    );
}

const asJobs = <T>(
  write: boolean,
  fn: (k: PgKernelTx) => Promise<T>,
): Promise<T> => {
  const run = (): Promise<T> => withJobsUow({ write }, fn);
  return orgContextStorage.getStore() ? run() : system('janitor.orgPurge', run);
};

/** Runs `fn` as the organisation (node role) or as the jobs role. */
function inRole<T>(
  orgId: string,
  asOrgRole: boolean,
  write: boolean,
  fn: (k: PgKernelTx) => Promise<T>,
): Promise<T> {
  return asOrgRole
    ? asOrg(orgId, () => inUnit(undefined, { write, fresh: true }, fn))
    : asJobs(write, fn);
}

const ms = (v: unknown): Date | undefined =>
  typeof v === 'number' ? new Date(v) : undefined;

/** The progress object of a track inside `identity.orgs.erase` (the `deleted` track at its top level, as on MongoDB). */
const trackPath = (track: OrgEraseTrack): string[] =>
  track === 'deleted' ? [] : ['selected'];

export class PgOrgEraseRepository implements OrgEraseRepository {
  /** Every removed organisation not erased yet, read a page at a time. */
  private async deletedOrgs(): Promise<
    Array<{ org_id: string; deleted_at: Date | null; deactivated: boolean }>
  > {
    const all: Array<{
      org_id: string;
      deleted_at: Date | null;
      deactivated: boolean;
    }> = [];
    for (let after = ''; ;) {
      const rows = await inPreOrgUnit({ write: false }, async (k) => {
        const { rows: page } = await k.query<{
          org_id: string;
          deleted_at: Date | null;
          deactivated: boolean;
        }>(
          '/* pipeshub:identity.deleted_orgs */ SELECT org_id, deleted_at, deactivated FROM identity.deleted_orgs($1, $2)',
          [after, DELETED_ORGS_PAGE],
        );
        return page;
      });
      all.push(...rows);
      const last = rows[rows.length - 1];
      if (rows.length < DELETED_ORGS_PAGE || !last) return all;
      after = last.org_id;
    }
  }

  private orgUnit<T>(
    orgId: string,
    write: boolean,
    fn: (k: PgKernelTx) => Promise<T>,
  ): Promise<T> {
    return inRole(orgId, true, write, fn);
  }

  async listDeleted(): Promise<string[]> {
    return (await this.deletedOrgs()).map((o) => o.org_id);
  }

  async stampMissingDeletedAt(now: Date, limit: number): Promise<number> {
    let stamped = 0;
    for (const org of (await this.deletedOrgs())
      .filter((o) => o.deleted_at === null)
      .slice(0, limit)) {
      stamped += await this.orgUnit(org.org_id, true, async (k) => {
        const { rowCount } = await k.query(
          '/* pipeshub:identity.org_stamp_deleted_at */ UPDATE identity.orgs SET deleted_at = $2 WHERE org_id = $1 AND is_deleted AND deleted_at IS NULL',
          [k.orgId, now],
        );
        return rowCount ?? 0;
      });
    }
    return stamped;
  }

  async listUndeactivated(limit: number): Promise<DeletedOrg[]> {
    return (await this.deletedOrgs())
      .filter((o) => !o.deactivated)
      .slice(0, limit)
      .map((o) => ({
        id: o.org_id,
        ...(o.deleted_at ? { deletedAt: o.deleted_at } : {}),
      }));
  }

  async markDeactivated(orgId: string, at: Date): Promise<void> {
    await this.orgUnit(orgId, true, (k) =>
      k.query(
        `/* pipeshub:identity.org_mark_deactivated */ UPDATE identity.orgs SET erase = jsonb_set(COALESCE(erase, '{}'::jsonb), '{deactivatedAt}', to_jsonb($2::bigint))
          WHERE org_id = $1`,
        [orgId, at.getTime()],
      ),
    );
  }

  async listEraseDue(
    cutoff: Date,
    limit: number,
    now: Date = new Date(),
  ): Promise<DeletedOrg[]> {
    const due: DeletedOrg[] = [];
    // `identity.deleted_orgs` does not return the progress, so each candidate's retry time is read in its own unit, in
    // delete order, until `limit` are found: one waiting out a failed check holds no slot.
    for (const o of (await this.deletedOrgs())
      .filter(
        (r): r is typeof r & { deleted_at: Date } =>
          r.deleted_at !== null && r.deleted_at <= cutoff,
      )
      .sort((a, b) => a.deleted_at.getTime() - b.deleted_at.getTime())) {
      if (due.length >= limit) break;
      const { retryAt } = await this.getProgress(o.org_id, 'deleted');
      if (retryAt && retryAt > now) continue;
      due.push({ id: o.org_id, deletedAt: o.deleted_at });
    }
    return due;
  }

  async getProgress(
    orgId: string,
    track: OrgEraseTrack,
  ): Promise<OrgEraseProgress> {
    const p = await this.orgUnit(orgId, false, async (k) => {
      const { rows } = await k.query<{ p: Record<string, unknown> | null }>(
        '/* pipeshub:identity.org_erase_progress */ SELECT o.erase #> $2::text[] AS p FROM identity.orgs o WHERE o.org_id = $1',
        [orgId, trackPath(track)],
      );
      return rows[0]?.p ?? null;
    });
    if (!p) return {};
    const check = p.zeroCheck as
      | { at?: number; ok?: boolean; residual?: Record<string, number> }
      | undefined;
    const requestedAt = ms(p.requestedAt);
    const erasedAt = ms(p.erasedAt);
    const retryAt = ms(p.retryAt);
    return {
      ...(requestedAt ? { requestedAt } : {}),
      ...(typeof p.attempts === 'number' ? { attempts: p.attempts } : {}),
      ...(check
        ? {
            zeroCheck: {
              at: new Date(check.at ?? 0),
              ok: check.ok === true,
              residual: check.residual ?? {},
            },
          }
        : {}),
      ...(erasedAt ? { erasedAt } : {}),
      ...(typeof p.residualChecks === 'number'
        ? { residualChecks: p.residualChecks }
        : {}),
      ...(retryAt ? { retryAt } : {}),
    };
  }

  /** Merges `set` into the track's progress and drops `unset` from it, in one statement. */
  private async writeProgress(
    orgId: string,
    track: OrgEraseTrack,
    set: Record<string, unknown>,
    unset: string[],
    counter: 'attempts' | 'residualChecks' | null,
    scrub: readonly TombstoneField[] = [],
  ): Promise<void> {
    const path = trackPath(track);
    const cols = scrub.map((f) => COLUMN[f]);
    await this.orgUnit(orgId, true, (k) =>
      k.query(
        fill(WRITE_PROGRESS, {
          SCRUB: cols.length ? `, ${cols.join(', ')}` : '',
        }),
        [orgId, path, JSON.stringify(set), unset, counter],
      ),
    );
  }

  async markRequested(
    orgId: string,
    track: OrgEraseTrack,
    at: Date,
    retry: boolean,
  ): Promise<void> {
    await this.writeProgress(
      orgId,
      track,
      { requestedAt: at.getTime() },
      [],
      retry ? 'attempts' : null,
    );
  }

  async markChecked(
    orgId: string,
    track: OrgEraseTrack,
    check: OrgZeroCheck,
    scrub: readonly TombstoneField[],
    retryAt?: Date,
  ): Promise<void> {
    const zeroCheck = {
      at: check.at.getTime(),
      ok: check.ok,
      residual: check.residual,
    };
    if (check.ok)
      await this.writeProgress(
        orgId,
        track,
        { zeroCheck, erasedAt: check.at.getTime() },
        [],
        null,
        scrub,
      );
    else
      await this.writeProgress(
        orgId,
        track,
        { zeroCheck, ...(retryAt ? { retryAt: retryAt.getTime() } : {}) },
        ['requestedAt'],
        retryAt ? 'residualChecks' : null,
      );
  }

  /** The tables in the role that may delete from them; a table neither role may delete from is reported as an error. */
  private async tables(orgId: string): Promise<OrgTable[]> {
    const mine = await this.orgUnit(orgId, false, orgTables);
    const theirs = mine.some((t) => !t.canDelete)
      ? await asJobs(false, orgTables)
      : [];
    const jobs = new Map(theirs.map((t) => [t.kind, t.canDelete]));
    const stuck = mine
      .filter((t) => !t.canDelete && !jobs.get(t.kind))
      .map((t) => t.kind);
    if (stuck.length)
      throw new Error(
        `no role may delete the organisation's rows of ${stuck.join(', ')}`,
      );
    return mine.map((t) => ({ kind: t.kind, sql: t.sql, asOrg: t.canDelete }));
  }

  private where(t: OrgTable): { sql: string; params: unknown[] } {
    const shared = SHARED[t.kind];
    return shared
      ? { sql: `x.org_id = $1 AND ${shared.sql}`, params: shared.params }
      : { sql: 'x.org_id = $1', params: [] };
  }

  async deleteOrgDocs(
    orgId: string,
    retained: ReadonlySet<string>,
  ): Promise<Record<string, number>> {
    assertKnownKinds(retained);
    const removed: Record<string, number> = {};
    const tables = (await this.tables(orgId)).filter(
      (t) => !retained.has(t.kind),
    );
    await this.deleteTables(orgId, tables, removed);
    for (const n of NAMING) {
      for (;;) {
        const gone = await asJobs(true, async (k) => {
          const { rowCount } = await k.query(
            fill(DELETE_NAMING, { T: n.from, W: n.where }),
            [orgId],
          );
          return rowCount ?? 0;
        });
        if (gone > 0) removed[n.kind] = (removed[n.kind] ?? 0) + gone;
        if (gone < BATCH) break;
      }
    }
    return removed;
  }

  /** A table another one references is removed once the referencing rows are gone: tables that hit a foreign key go again. */
  private async deleteTables(
    orgId: string,
    tables: OrgTable[],
    removed: Record<string, number>,
  ): Promise<void> {
    let pending = tables;
    while (pending.length) {
      const blocked: OrgTable[] = [];
      let fkError: unknown;
      for (const t of pending) {
        const w = this.where(t);
        try {
          for (;;) {
            const n = await inRole(orgId, t.asOrg, true, async (k) => {
              const { rowCount } = await k.query(
                fill(DELETE_ROWS, { T: t.sql, W: w.sql }),
                [orgId, ...w.params],
              );
              return rowCount ?? 0;
            });
            if (n > 0) removed[t.kind] = (removed[t.kind] ?? 0) + n;
            if (n < BATCH) break;
          }
        } catch (error) {
          if ((error as { code?: string }).code !== '23503') throw error;
          blocked.push(t);
          fkError = error;
        }
      }
      if (blocked.length === pending.length) throw fkError;
      pending = blocked;
    }
  }

  async countOrgDocs(
    orgId: string,
    retained: ReadonlySet<string>,
  ): Promise<Record<string, number>> {
    assertKnownKinds(retained);
    const counts: Record<string, number> = {};
    for (const t of await this.tables(orgId)) {
      if (retained.has(t.kind)) continue;
      const w = this.where(t);
      const n = await inRole(orgId, t.asOrg, false, async (k) => {
        const { rows } = await k.query<{ n: number }>(
          fill(COUNT_ROWS, { T: t.sql, W: w.sql }),
          [orgId, ...w.params],
        );
        return rows[0]?.n ?? 0;
      });
      if (n > 0) counts[t.kind] = n;
    }
    for (const n of NAMING) {
      const c = await asJobs(false, async (k) => {
        const { rows } = await k.query<{ n: number }>(
          fill(COUNT_NAMING, { T: n.from, W: n.where }),
          [orgId],
        );
        return rows[0]?.n ?? 0;
      });
      if (c > 0) counts[n.kind] = c;
    }
    return counts;
  }

  async listUserEmails(orgId: string): Promise<string[]> {
    return this.orgUnit(orgId, false, async (k) => {
      const { rows } = await k.query<{ email: string | null }>(
        '/* pipeshub:identity.org_user_emails */ SELECT u.email FROM identity.users u WHERE u.org_id = $1',
        [orgId],
      );
      return rows.map((r) => r.email).filter((e): e is string => Boolean(e));
    });
  }
}
