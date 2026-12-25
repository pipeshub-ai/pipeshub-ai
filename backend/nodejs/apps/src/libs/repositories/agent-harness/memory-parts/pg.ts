import {
  authorOfPartition,
  holderCurrent,
  partitionKeyOf,
  type PartRegistration,
  type PartRow,
} from '../../../../modules/agent-harness/domain/memory-parts';
import type {
  PartChangeMarks,
  PartRegistry,
  StoredHolder,
} from '../../../../modules/agent-harness/ports/part-registry';
import { createHash } from 'node:crypto';
import { registerLockKey } from '../../../db/lock-keys';
import { fill } from '../../pg-util';
import { crossOrgUnit } from '../pg-documents/ambient';
import { orgOrJobsUnit } from '../pg-documents/org-or-jobs';
import { rowRegion, type PgKernelTx } from '../pg-documents/pg';

const REASON = 'memory_parts';

/** One lock per conversation: its puts and removals read the holders they replace only once it is held. */
const SESSION_LOCK = registerLockKey('memory_part_session', 7405);

const lockObjectOf = (orgId: string, sessionId: string): number =>
  createHash('md5').update(`${orgId}/${sessionId}`).digest().readInt32BE(0);

/** Takes the conversations' locks in one statement, ascending, so two writes that share conversations never wait in a cycle. */
async function lockSessions(
  k: PgKernelTx,
  orgId: string,
  sessionIds: readonly string[],
): Promise<void> {
  const objects = [
    ...new Set(sessionIds.map((s) => lockObjectOf(orgId, s))),
  ].sort((a, b) => a - b);
  await k.query(
    `/* pipeshub:harness.memory_part_session_locks */ SELECT pg_advisory_xact_lock($1::int, o)
      FROM (SELECT o FROM unnest($2::int[]) AS u(o) ORDER BY o) q`,
    [SESSION_LOCK.classId, objects],
  );
}

interface HolderRow {
  session_id: string;
  message_id: string;
  content_key: string;
  part_version_id: string;
  part_kind: 'user' | 'answer';
  content_rev: string | number;
  content_hash: string;
  author_id: string;
  suspended: boolean;
  project_id: string | null;
  agent_key: string | null;
}

const holderOf = (r: HolderRow): StoredHolder => ({
  sessionId: r.session_id,
  messageId: r.message_id,
  contentKey: r.content_key,
  partVersionId: r.part_version_id,
  partKind: r.part_kind,
  contentRev: Number(r.content_rev),
  contentHash: r.content_hash,
  authorId: r.author_id,
  suspended: r.suspended,
  projectId: r.project_id,
  agentKey: r.agent_key,
});

const HOLDER_COLUMNS = `session_id, message_id, content_key, part_version_id, part_kind, content_rev, content_hash,
  author_id, suspended, project_id, agent_key`;

/**
 * `PartRegistry` over `harness.memory_parts` and `harness.memory_part_holders`. A holder names its content row by a
 * foreign key, so a content row cannot go while a holder that a concurrent put just wrote still names it: that put
 * fails and is retried, never left pointing at nothing. Every statement names `org_id`.
 *
 * With `marks`, every write marks what it changed for the memory index in its own unit: the feed and the outbox join the
 * unit open in this async context, so the mark commits or rolls back with the write.
 */
export class PgPartRegistry implements PartRegistry {
  constructor(private readonly marks?: PartChangeMarks) {}

  private async mark(
    orgId: string,
    before: readonly StoredHolder[],
    after: readonly StoredHolder[],
  ): Promise<void> {
    if (before.length + after.length > 0)
      await this.marks?.changed(orgId, before, after);
  }

  private unit<T>(
    orgId: string,
    write: boolean,
    fn: (k: PgKernelTx) => Promise<T>,
  ): Promise<T> {
    return orgOrJobsUnit(undefined, orgId, REASON, { write }, fn);
  }

  putHolders(
    orgId: string,
    items: readonly PartRegistration[],
    // PostgreSQL reads the holders again inside the write's own unit (one statement), so a known list is not used.
    _known?: readonly StoredHolder[],
  ): Promise<void> {
    if (items.length === 0) return Promise.resolve();
    return this.unit(orgId, true, async (k) => {
      // Held to commit: a concurrent sync of the same conversation waits, so the holders read next are the ones replaced.
      await lockSessions(
        k,
        orgId,
        items.map((i) => i.holder.sessionId),
      );
      const { rows } = await k.query<HolderRow>(
        fill(
          `/* pipeshub:harness.memory_part_holders_of_messages */ SELECT @{COLS}
          FROM harness.memory_part_holders
          WHERE org_id = $1 AND (session_id, message_id) IN (SELECT * FROM unnest($2::text[], $3::text[]))`,
          { COLS: HOLDER_COLUMNS },
        ),
        [
          orgId,
          items.map((i) => i.holder.sessionId),
          items.map((i) => i.holder.messageId),
        ],
      );
      const stored = new Map(
        rows.map((r) => [`${r.session_id}\u0000${r.message_id}`, holderOf(r)]),
      );
      const changed = new Map<string, PartRegistration>();
      const left = new Set<string>();
      for (const item of items) {
        const id = `${item.holder.sessionId}\u0000${item.holder.messageId}`;
        const before = stored.get(id);
        if (before !== undefined && holderCurrent(before, item)) continue;
        // A sync that read the message before a later edit never puts back the older words.
        if (before !== undefined && before.contentRev > item.holder.contentRev)
          continue;
        changed.set(id, item);
        if (before !== undefined && before.contentKey !== item.part.contentKey)
          left.add(before.contentKey);
      }
      const put = [...changed.values()];
      if (put.length === 0) return;
      const now = Date.now();
      // One row per content: the same words held twice in one write (a fork applied with its source) would make the
      // upsert touch a row twice, which PostgreSQL refuses.
      const contents = [
        ...new Map(put.map((i) => [i.part.contentKey, i])).values(),
      ];
      await k.query(
        `/* pipeshub:harness.memory_parts_register */ INSERT INTO harness.memory_parts
          (org_id, content_key, part_version_id, author_id, partition_key, speaker, said_at, zone, origins,
           registered_at, touched_at, region)
          SELECT $1, c, v, a, pk, s, t, z, o::jsonb, $9, $9, $10
          FROM unnest($2::text[], $3::text[], $4::text[], $5::text[], $6::text[], $7::bigint[], $8::text[], $11::text[])
            AS u(c, v, a, pk, s, t, z, o)
          ON CONFLICT (org_id, content_key) DO UPDATE SET touched_at = GREATEST(harness.memory_parts.touched_at, EXCLUDED.touched_at)`,
        [
          orgId,
          contents.map((i) => i.part.contentKey),
          contents.map((i) => i.holder.partVersionId),
          contents.map((i) => i.part.authorId),
          contents.map((i) => i.part.partitionKey),
          contents.map((i) => i.part.speaker),
          contents.map((i) => i.part.saidAt),
          contents.map((i) => i.part.zone),
          now,
          rowRegion(),
          contents.map((i) => JSON.stringify(i.part.origins)),
        ],
      );
      await k.query(
        fill(
          `/* pipeshub:harness.memory_part_holders_put */ INSERT INTO harness.memory_part_holders
          (org_id, @{COLS}, region)
          SELECT $1, s, m, c, v, pk, r, h, au, su, p, a, $13
          FROM unnest($2::text[], $3::text[], $4::text[], $5::text[], $6::text[], $7::bigint[], $8::text[],
                      $9::text[], $10::boolean[], $11::text[], $12::text[]) AS u(s, m, c, v, pk, r, h, au, su, p, a)
          ON CONFLICT (org_id, session_id, message_id) DO UPDATE SET
            content_key = EXCLUDED.content_key, part_version_id = EXCLUDED.part_version_id,
            part_kind = EXCLUDED.part_kind, content_rev = EXCLUDED.content_rev, content_hash = EXCLUDED.content_hash,
            author_id = EXCLUDED.author_id, suspended = EXCLUDED.suspended, project_id = EXCLUDED.project_id,
            agent_key = EXCLUDED.agent_key`,
          { COLS: HOLDER_COLUMNS },
        ),
        [
          orgId,
          put.map((i) => i.holder.sessionId),
          put.map((i) => i.holder.messageId),
          put.map((i) => i.part.contentKey),
          put.map((i) => i.holder.partVersionId),
          put.map((i) => i.holder.partKind),
          put.map((i) => i.holder.contentRev),
          put.map((i) => i.holder.contentHash),
          put.map((i) => i.holder.authorId),
          put.map((i) => i.holder.suspended),
          put.map((i) => i.holder.projectId),
          put.map((i) => i.holder.agentKey),
          rowRegion(),
        ],
      );
      await this.dropEmptied(k, orgId, [...left]);
      await this.mark(
        orgId,
        [...changed.keys()].flatMap((id) => stored.get(id) ?? []),
        put.map(({ part, holder }) => ({
          ...holder,
          contentKey: part.contentKey,
        })),
      );
    });
  }

  removeHolders(
    orgId: string,
    sessionId: string,
    messageIds?: readonly string[],
  ): Promise<number> {
    return this.unit(orgId, true, async (k) => {
      await lockSessions(k, orgId, [sessionId]);
      const { rows } = await k.query<HolderRow>(
        fill(
          `/* pipeshub:harness.memory_part_holders_remove */ DELETE FROM harness.memory_part_holders
          WHERE org_id = $1 AND session_id = $2 AND ($3::text[] IS NULL OR message_id = ANY($3::text[]))
          RETURNING @{COLS}`,
          { COLS: HOLDER_COLUMNS },
        ),
        [orgId, sessionId, messageIds === undefined ? null : [...messageIds]],
      );
      await this.dropEmptied(k, orgId, [
        ...new Set(rows.map((r) => r.content_key)),
      ]);
      await this.mark(orgId, rows.map(holderOf), []);
      return rows.length;
    });
  }

  setSessionState(
    orgId: string,
    sessionId: string,
    state: {
      suspended: boolean;
      projectId: string | null;
      agentKey: string | null;
    },
  ): Promise<number> {
    return this.unit(orgId, true, async (k) => {
      await lockSessions(k, orgId, [sessionId]);
      // Only a suspension or a resumption changes what the index holds; a move or a link does not.
      const { rows: flipped } = await k.query<HolderRow>(
        fill(
          `/* pipeshub:harness.memory_part_holders_flipping */ SELECT @{COLS}
          FROM harness.memory_part_holders
          WHERE org_id = $1 AND session_id = $2 AND suspended IS DISTINCT FROM $3`,
          { COLS: HOLDER_COLUMNS },
        ),
        [orgId, sessionId, state.suspended],
      );
      const { rowCount } = await k.query(
        `/* pipeshub:harness.memory_part_holders_state */ UPDATE harness.memory_part_holders
          SET suspended = $3, project_id = $4, agent_key = $5
          WHERE org_id = $1 AND session_id = $2
            AND (suspended IS DISTINCT FROM $3 OR project_id IS DISTINCT FROM $4 OR agent_key IS DISTINCT FROM $5)`,
        [orgId, sessionId, state.suspended, state.projectId, state.agentKey],
      );
      await this.mark(
        orgId,
        flipped.map(holderOf),
        flipped.map((r) => ({ ...holderOf(r), suspended: state.suspended })),
      );
      return rowCount ?? 0;
    });
  }

  holdersOfSession(orgId: string, sessionId: string): Promise<StoredHolder[]> {
    return this.unit(orgId, false, async (k) => {
      const { rows } = await k.query<HolderRow>(
        fill(
          `/* pipeshub:harness.memory_part_holders_of_session */ SELECT @{COLS}
          FROM harness.memory_part_holders WHERE org_id = $1 AND session_id = $2 ORDER BY message_id`,
          { COLS: HOLDER_COLUMNS },
        ),
        [orgId, sessionId],
      );
      return rows.map(holderOf);
    });
  }

  /** The holders of several conversations in one statement. */
  holdersOfSessions(
    orgId: string,
    sessionIds: readonly string[],
  ): Promise<StoredHolder[]> {
    if (sessionIds.length === 0) return Promise.resolve([]);
    return this.unit(orgId, false, async (k) => {
      const { rows } = await k.query<HolderRow>(
        fill(
          `/* pipeshub:harness.memory_part_holders_of_sessions */ SELECT @{COLS}
          FROM harness.memory_part_holders WHERE org_id = $1 AND session_id = ANY($2::text[])
          ORDER BY session_id, message_id`,
          { COLS: HOLDER_COLUMNS },
        ),
        [orgId, [...new Set(sessionIds)]],
      );
      return rows.map(holderOf);
    });
  }

  byContentKeys(
    orgId: string,
    contentKeys: readonly string[],
  ): Promise<PartRow[]> {
    const keys = [...new Set(contentKeys)].sort();
    if (keys.length === 0) return Promise.resolve([]);
    return this.unit(orgId, false, async (k) => {
      const { rows: parts } = await k.query<{
        content_key: string;
        part_version_id: string;
        author_id: string;
        partition_key: string;
        speaker: 'user' | 'assistant';
        said_at: string | number;
        zone: string | null;
        origins: PartRow['origins'];
        registered_at: string | number;
      }>(
        `/* pipeshub:harness.memory_parts_by_keys */ SELECT content_key, part_version_id, author_id, partition_key,
          speaker, said_at, zone, origins, registered_at
          FROM harness.memory_parts WHERE org_id = $1 AND content_key = ANY($2::text[]) ORDER BY content_key`,
        [orgId, keys],
      );
      const { rows: holders } = await k.query<HolderRow>(
        fill(
          `/* pipeshub:harness.memory_part_holders_by_keys */ SELECT @{COLS}
          FROM harness.memory_part_holders WHERE org_id = $1 AND content_key = ANY($2::text[])
          ORDER BY session_id, message_id`,
          { COLS: HOLDER_COLUMNS },
        ),
        [orgId, keys],
      );
      return parts.map((p) => {
        const held = holders
          .filter((h) => h.content_key === p.content_key)
          .map((h) => {
            const { contentKey: _c, ...rest } = holderOf(h);
            return rest;
          });
        return {
          orgId,
          contentKey: p.content_key,
          partVersionId: p.part_version_id,
          authorId: p.author_id,
          partitionKey: p.partition_key,
          speaker: p.speaker,
          saidAt: Number(p.said_at),
          zone: p.zone,
          origins: p.origins,
          registeredAt: Number(p.registered_at),
          holders: held,
          suspended: held.length > 0 && held.every((h) => h.suspended),
        };
      });
    });
  }

  sessionsAfter(
    orgId: string,
    after: string | null,
    limit: number,
  ): Promise<string[]> {
    return this.unit(orgId, false, async (k) => {
      const { rows } = await k.query<{ session_id: string }>(
        `/* pipeshub:harness.memory_part_sessions_after */ SELECT DISTINCT session_id FROM harness.memory_part_holders
          WHERE org_id = $1 AND ($2::text IS NULL OR session_id > $2) ORDER BY session_id LIMIT $3`,
        [orgId, after, Math.max(limit, 1)],
      );
      return rows.map((r) => r.session_id);
    });
  }

  contentKeysOf(
    orgId: string,
    partitionKey: string,
    after: string | null,
    limit: number,
  ): Promise<string[]> {
    const authorId = authorOfPartition(partitionKey);
    if (authorId === null) return Promise.resolve([]);
    return this.unit(orgId, false, async (k) => {
      // By author (`memory_parts_by_author`): a partition is its author's, so the key names the same rows.
      // shortcut: each page reads and sorts the author's rows; add (org_id, author_id, content_key) past ~10^5 parts a person.
      const { rows } = await k.query<{ content_key: string }>(
        `/* pipeshub:harness.memory_parts_of_partition */ SELECT content_key FROM harness.memory_parts
          WHERE org_id = $1 AND author_id = $2 AND partition_key = $3 AND ($4::text IS NULL OR content_key > $4)
          ORDER BY content_key LIMIT $5`,
        [orgId, authorId, partitionKey, after, Math.max(limit, 1)],
      );
      return rows.map((r) => r.content_key);
    });
  }
  partitionsAfter(
    orgId: string,
    after: string | null,
    limit: number,
  ): Promise<string[]> {
    return this.unit(orgId, false, async (k) => {
      const { rows } = await k.query<{ partition_key: string }>(
        `/* pipeshub:harness.memory_part_partitions_after */ SELECT DISTINCT partition_key FROM harness.memory_parts
          WHERE org_id = $1 AND ($2::text IS NULL OR partition_key > $2) ORDER BY partition_key LIMIT $3`,
        [orgId, after, Math.max(limit, 1)],
      );
      return rows.map((r) => r.partition_key);
    });
  }
  ping(): Promise<void> {
    return crossOrgUnit(REASON, { write: false }, async (k) => {
      await k.query(`/* pipeshub:harness.memory_parts_ping */ SELECT 1`);
    });
  }

  /** Across orgs, as the jobs role: the reconciler's sweep for orgs that are gone. */
  orgs(): Promise<string[]> {
    return crossOrgUnit(REASON, { write: false }, async (k) => {
      const { rows } = await k.query<{ org_id: string }>(
        `/* pipeshub:harness.memory_parts_orgs */ SELECT org_id FROM harness.memory_parts
          UNION SELECT org_id FROM harness.memory_part_holders ORDER BY org_id`,
      );
      return rows.map((r) => r.org_id);
    });
  }

  counts(orgId: string): Promise<{ parts: number; holders: number }> {
    return this.unit(orgId, false, async (k) => {
      const { rows } = await k.query<{ parts: string; holders: string }>(
        `/* pipeshub:harness.memory_parts_counts */ SELECT
          (SELECT count(*) FROM harness.memory_parts WHERE org_id = $1) AS parts,
          (SELECT count(*) FROM harness.memory_part_holders WHERE org_id = $1) AS holders`,
        [orgId],
      );
      return {
        parts: Number(rows[0]?.parts ?? 0),
        holders: Number(rows[0]?.holders ?? 0),
      };
    });
  }

  /** A holder cannot outlive its content here (the foreign key); only content rows no holder names can be left. */
  repairOrphans(orgId: string): Promise<{ parts: number; holders: number }> {
    return this.unit(orgId, true, async (k) => {
      const { rows } = await k.query<{ content_key: string }>(
        `/* pipeshub:harness.memory_parts_unheld */ SELECT p.content_key FROM harness.memory_parts p
          WHERE p.org_id = $1 AND NOT EXISTS (SELECT 1 FROM harness.memory_part_holders h
                                              WHERE h.org_id = p.org_id AND h.content_key = p.content_key)`,
        [orgId],
      );
      const parts = await this.dropEmptied(
        k,
        orgId,
        rows.map((r) => r.content_key),
      );
      return { parts, holders: 0 };
    });
  }

  eraseAuthor(orgId: string, authorId: string): Promise<number> {
    return this.unit(orgId, true, async (k) => {
      // The holders go with their content (ON DELETE CASCADE).
      const { rowCount } = await k.query(
        `/* pipeshub:harness.memory_parts_erase_author */ DELETE FROM harness.memory_parts
          WHERE org_id = $1 AND author_id = $2`,
        [orgId, authorId],
      );
      await this.marks?.erased(orgId, partitionKeyOf(authorId));
      return rowCount ?? 0;
    });
  }

  eraseOrg(orgId: string): Promise<number> {
    return this.unit(orgId, true, async (k) => {
      const { rowCount } = await k.query(
        `/* pipeshub:harness.memory_parts_erase_org */ DELETE FROM harness.memory_parts WHERE org_id = $1`,
        [orgId],
      );
      return rowCount ?? 0;
    });
  }

  private async dropEmptied(
    k: PgKernelTx,
    orgId: string,
    contentKeys: readonly string[],
  ): Promise<number> {
    if (contentKeys.length === 0) return 0;
    // Lock the content rows first, in key order, then check for holders in a statement of its own. Checked in the
    // DELETE alone, the check runs on the statement's snapshot: two removals of a content's last two holders each still
    // see the other's, and a DELETE that waited on a put's lock deletes the content that put's new holder names (and
    // the cascade takes that holder).
    await k.query(
      `/* pipeshub:harness.memory_parts_lock_emptied */ SELECT content_key FROM harness.memory_parts
        WHERE org_id = $1 AND content_key = ANY($2::text[]) ORDER BY content_key FOR UPDATE`,
      [orgId, [...contentKeys]],
    );
    const { rowCount } = await k.query(
      `/* pipeshub:harness.memory_parts_drop_emptied */ DELETE FROM harness.memory_parts p
        WHERE p.org_id = $1 AND p.content_key = ANY($2::text[])
          AND NOT EXISTS (SELECT 1 FROM harness.memory_part_holders h
                          WHERE h.org_id = p.org_id AND h.content_key = p.content_key)`,
      [orgId, contentKeys],
    );
    return rowCount ?? 0;
  }
}
