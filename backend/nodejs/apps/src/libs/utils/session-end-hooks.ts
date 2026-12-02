import {
  markMembershipsEnded,
  markOrgSessionsEnded,
} from './session-ended-marker';
import { afterCommit } from './transaction-follow-up';

type Update = Record<string, unknown> | unknown[] | null;

/**
 * What these hooks need of a document schema and of the queries and documents it hands them. Declared here, in the shape
 * the schema's own hook methods have, so that this file does not depend on the document store (the repositories own it).
 */
interface HookQuery {
  op: string;
  model: {
    find(
      filter: unknown,
      projection: string,
      options: { session?: unknown; sort?: unknown },
    ): {
      limit(n: number): { lean<T>(): Promise<T> };
      lean<T>(): Promise<T>;
    };
  };
  getUpdate(): unknown;
  getFilter(): unknown;
  getOptions(): { session?: unknown; sort?: unknown };
}
interface HookDocument {
  $locals: Locals;
  isModified(path: string): boolean;
  isDeleted?: boolean;
  $session(): unknown;
  _id: unknown;
  orgId?: unknown;
}
interface HookedSchema {
  pre(op: string | string[], fn: (this: never) => unknown): unknown;
  post(
    op: string | string[],
    fn: (this: never, doc: never) => unknown,
  ): unknown;
}

interface Locals {
  removed?: boolean;
}

const UPDATE_OPS = ['updateOne', 'updateMany', 'findOneAndUpdate'];

/** Whether an update marks the document removed (`isDeleted: true`, plain or under `$set`). */
export function setsRemoved(update: Update | undefined): boolean {
  if (update === null || update === undefined || Array.isArray(update)) {
    return false;
  }
  const direct = update['isDeleted'] === true;
  const set = update['$set'] as { isDeleted?: unknown } | undefined;
  return direct || set?.isDeleted === true;
}

/** Hooks a document schema with a `save` and a set of update operations, whatever the schema's own type. */
function hooks(schema: object): {
  pre: (
    op: string | string[],
    fn: (this: HookQuery & HookDocument) => unknown,
  ) => void;
  post: (
    op: string | string[],
    fn: (this: HookQuery, doc: HookDocument | null) => unknown,
  ) => void;
} {
  const s = schema as unknown as HookedSchema;
  return {
    pre: (op, fn) => void s.pre(op, fn),
    post: (op, fn) => void s.post(op, fn),
  };
}

/**
 * Whatever writes a user row that ends a membership (an admin removes the person, they leave, SCIM or a directory
 * suspends them, the organisation is removed), the sessions of the people it ended are recorded for the Python
 * services. The hooks see the writes by save and by update; the ones by update look up who the update is about before
 * it runs, because afterwards the rows no longer match the filter they were chosen by.
 */
export function attachMembershipEndHooks(schema: object): void {
  const aboutToEnd = new WeakMap<
    object,
    Array<{ orgId: unknown; userId: unknown }>
  >();
  const { pre, post } = hooks(schema);

  pre('save', function () {
    this.$locals.removed =
      this.isModified('isDeleted') && this.isDeleted === true;
  });
  post('save', async function (doc) {
    if (doc === null || doc.$locals.removed !== true) return;
    doc.$locals.removed = false;
    await afterCommit(doc.$session(), () =>
      markMembershipsEnded([{ orgId: doc.orgId, userId: doc._id }]),
    );
  });

  pre(UPDATE_OPS, async function () {
    if (!setsRemoved(this.getUpdate() as Update)) return;
    // In the write's own session (so rows the same transaction wrote are seen) and in its order (so a sorted
    // single-row update picks the same row).
    const { session, sort } = this.getOptions();
    const matching = this.model.find(this.getFilter(), '_id orgId', {
      session,
      sort,
    });
    const rows = await (
      this.op === 'updateMany' ? matching : matching.limit(1)
    ).lean<Array<{ _id: unknown; orgId: unknown }>>();
    aboutToEnd.set(
      this,
      rows.map((r) => ({ orgId: r.orgId, userId: r._id })),
    );
  });
  post(UPDATE_OPS, async function (doc) {
    let rows = aboutToEnd.get(this);
    if (rows === undefined) return;
    aboutToEnd.delete(this);
    // findOneAndUpdate hands back the row it wrote: that one, rather than the earlier lookup; none when nothing matched.
    if (this.op === 'findOneAndUpdate') {
      rows =
        doc === null || doc === undefined || doc._id === undefined
          ? []
          : [{ orgId: doc.orgId ?? rows[0]?.orgId, userId: doc._id }];
    }
    await afterCommit(this.getOptions().session, () =>
      markMembershipsEnded(rows),
    );
  });
}

/** An organisation that is removed ends the sessions of everyone in it. */
export function attachOrgRemovalHooks(schema: object): void {
  const aboutToEnd = new WeakMap<object, unknown[]>();
  const { pre, post } = hooks(schema);

  pre('save', function () {
    this.$locals.removed =
      this.isModified('isDeleted') && this.isDeleted === true;
  });
  post('save', async function (doc) {
    if (doc === null || doc.$locals.removed !== true) return;
    doc.$locals.removed = false;
    await afterCommit(doc.$session(), () =>
      markOrgSessionsEnded(String(doc._id)),
    );
  });

  pre(UPDATE_OPS, async function () {
    if (!setsRemoved(this.getUpdate() as Update)) return;
    const { session, sort } = this.getOptions();
    const rows = await this.model
      .find(this.getFilter(), '_id', { session, sort })
      .lean<Array<{ _id: unknown }>>();
    aboutToEnd.set(
      this,
      rows.map((r) => r._id),
    );
  });
  post(UPDATE_OPS, async function () {
    const ids = aboutToEnd.get(this);
    if (ids === undefined) return;
    aboutToEnd.delete(this);
    await afterCommit(this.getOptions().session, async () => {
      await Promise.all(ids.map((id) => markOrgSessionsEnded(String(id))));
    });
  });
}
