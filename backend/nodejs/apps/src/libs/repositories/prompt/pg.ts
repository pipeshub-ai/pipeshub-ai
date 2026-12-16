/**
 * PostgreSQL implementation of the prompt library repository (`DOC_STORE=postgres`). Every statement names the organisation,
 * and row-level security holds it to the one the unit of work runs as. Who may change a row is part of the statement that
 * changes it, so a concurrent publish or unpublish cannot slip between a check and the write.
 */
import { stripNul } from '../strip-nul';
import {
  Params,
  assertOrg,
  fill,
  inUnit,
  likeEscape,
  newObjectId,
  oidOf,
} from '../pg-util';
import type { Tx } from '../uow';
import { kernelTx } from '../pg';
import type { Importable, ImportStats, NeutralDoc } from '../import';
import { importPromptDocs } from './pg-import';
import type {
  NewPrompt,
  PromptDto,
  PromptListQuery,
  PromptPatch,
  PromptRepository,
  PromptVisibility,
  PromptWriter,
} from './types';

interface Row {
  id: string;
  org_id: string;
  created_by: string;
  title: string;
  content: string;
  visibility: PromptVisibility;
  created_at: Date;
  updated_at: Date;
}

const dto = (r: Row): PromptDto => ({
  _id: r.id,
  orgId: r.org_id,
  createdBy: r.created_by,
  title: r.title,
  content: r.content,
  visibility: r.visibility,
  createdAt: r.created_at,
  updatedAt: r.updated_at,
});

const first = (rows: Row[]): PromptDto | null =>
  rows[0] ? dto(rows[0]) : null;

/** `$3` is the writer's id (null when it is not an id), `$4` whether they are an admin. */
const WRITABLE = `((visibility = 'private' AND created_by = $3::text) OR (visibility = 'org' AND $4::boolean))`;

export class PgPromptRepository implements PromptRepository, Importable {
  /** The migration copy: see ./pg-import. */
  importBatch(
    collection: string,
    docs: NeutralDoc[],
    tx: Tx,
  ): Promise<ImportStats> {
    return importPromptDocs(kernelTx(tx), collection, docs);
  }

  async create(input: NewPrompt): Promise<PromptDto> {
    const creator = oidOf(input.createdBy);
    if (!creator)
      throw new Error('the creator of a prompt must be a valid user id');
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, input.orgId);
      const text = stripNul(
        { title: input.title, content: input.content },
        'prompt',
        'row',
      );
      const { rows } = await k.query<Row>(
        `/* pipeshub:content.prompt_create */ INSERT INTO content.prompts
           (org_id, id, created_by, title, content, created_at, updated_at)
           VALUES ($1, $2, $3, $4, $5, $6, $6) RETURNING *`,
        [k.orgId, newObjectId(), creator, text.title, text.content, new Date()],
      );
      return dto(rows[0] as Row);
    });
  }

  async list(
    orgId: string,
    viewerId: string,
    query: PromptListQuery,
  ): Promise<{ rows: PromptDto[]; total: number }> {
    const me = oidOf(viewerId);
    if (!me) return { rows: [], total: 0 };
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const p = new Params();
      const where = [`org_id = ${p.add(k.orgId)}`];
      where.push(
        query.scope === 'mine'
          ? `created_by = ${p.add(me)}::text`
          : `visibility = 'org'`,
      );
      if (query.search) {
        const like = p.add(`%${likeEscape(query.search)}%`);
        where.push(`(title ILIKE ${like} OR content ILIKE ${like})`);
      }
      const filter = where.join(' AND ');
      const total = await k.query<{ n: number }>(
        fill(
          '/* pipeshub:content.prompt_count */ SELECT count(*)::int AS n FROM content.prompts WHERE @{A}',
          { A: filter },
        ),
        p.values,
      );
      const { rows } = await k.query<Row>(
        fill(
          '/* pipeshub:content.prompt_list */ SELECT * FROM content.prompts WHERE @{A} ORDER BY updated_at DESC, id DESC LIMIT @{B} OFFSET @{C}',
          { A: filter, B: p.add(query.limit), C: p.add(query.skip) },
        ),
        p.values,
      );
      return { rows: rows.map(dto), total: total.rows[0]?.n ?? 0 };
    });
  }

  async findVisible(
    orgId: string,
    viewerId: string,
    id: string,
  ): Promise<PromptDto | null> {
    const oid = oidOf(id);
    const me = oidOf(viewerId);
    if (!oid || !me) return null;
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<Row>(
        `/* pipeshub:content.prompt_find */ SELECT * FROM content.prompts
           WHERE org_id = $1 AND id = $2 AND (created_by = $3 OR visibility = 'org')`,
        [k.orgId, oid, me],
      );
      return first(rows);
    });
  }

  async update(
    orgId: string,
    id: string,
    writer: PromptWriter,
    patch: PromptPatch,
  ): Promise<PromptDto | null> {
    const oid = oidOf(id);
    if (!oid) return null;
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const text = stripNul(
        { title: patch.title ?? null, content: patch.content ?? null },
        'prompt',
        'patch',
      );
      const { rows } = await k.query<Row>(
        fill(
          `/* pipeshub:content.prompt_update */ UPDATE content.prompts
             SET title = COALESCE($5::text, title), content = COALESCE($6::text, content), updated_at = $7
             WHERE org_id = $1 AND id = $2 AND @{WRITABLE} RETURNING *`,
          { WRITABLE },
        ),
        [
          k.orgId,
          oid,
          oidOf(writer.userId) ?? null,
          writer.isAdmin,
          text.title,
          text.content,
          new Date(),
        ],
      );
      return first(rows);
    });
  }

  async delete(
    orgId: string,
    id: string,
    writer: PromptWriter,
  ): Promise<boolean> {
    const oid = oidOf(id);
    if (!oid) return false;
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{ id: string }>(
        fill(
          '/* pipeshub:content.prompt_delete */ DELETE FROM content.prompts WHERE org_id = $1 AND id = $2 AND @{WRITABLE} RETURNING id',
          { WRITABLE },
        ),
        [k.orgId, oid, oidOf(writer.userId) ?? null, writer.isAdmin],
      );
      return rows.length === 1;
    });
  }

  async publish(
    orgId: string,
    creatorId: string,
    id: string,
  ): Promise<PromptDto | null> {
    const oid = oidOf(id);
    const creator = oidOf(creatorId);
    if (!oid || !creator) return null;
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<Row>(
        `/* pipeshub:content.prompt_publish */ UPDATE content.prompts SET visibility = 'org', updated_at = $4
           WHERE org_id = $1 AND id = $2 AND created_by = $3 RETURNING *`,
        [k.orgId, oid, creator, new Date()],
      );
      return first(rows);
    });
  }

  async unpublish(orgId: string, id: string): Promise<PromptDto | null> {
    const oid = oidOf(id);
    if (!oid) return null;
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<Row>(
        `/* pipeshub:content.prompt_unpublish */ UPDATE content.prompts SET visibility = 'private', updated_at = $3
           WHERE org_id = $1 AND id = $2 AND visibility = 'org' RETURNING *`,
        [k.orgId, oid, new Date()],
      );
      return first(rows);
    });
  }
}
