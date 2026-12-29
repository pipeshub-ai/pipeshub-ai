import mongoose from 'mongoose';
import { Org } from '../../../modules/user_management/schema/org.schema';
import { Users } from '../../../modules/user_management/schema/users.schema';
import { OAuthAgentRegistration } from '../../../modules/oauth_provider/schema/oauth.agent_registration.schema';
import { FIRST_PARTY_DEVICE_CLIENT_ID } from '../../../modules/oauth_provider/constants/constants';
import { OutboxEvent } from '../outbox/schema/outbox.schema';
import type {
  DeletedOrg,
  OrgEraseProgress,
  OrgEraseRepository,
  OrgEraseTrack,
  OrgZeroCheck,
  TombstoneField,
} from './types';

const BATCH = 5_000;

// Any registered model, whatever its document type: only its orgId-scoped queries are used.
// eslint-disable-next-line @typescript-eslint/no-explicit-any
type AnyModel = mongoose.Model<any, unknown, unknown, unknown, any>;

/**
 * Documents of the organisation that other organisations use and that stay: the instance clients (dynamically
 * registered ones, the first-party device app) are stored in whichever organisation first needed them.
 */
const SHARED: Readonly<Record<string, Record<string, unknown>>> = {
  oauthApp: {
    $or: [{ isDynamic: true }, { clientId: FIRST_PARTY_DEVICE_CLIENT_ID }],
  },
};

/**
 * Outbox rows are keyed `user:<org>:<user>`, `org:<org>`, for the control plane's changes `cp:<org>`, or for a
 * conversation's change rows `conversation:<org>:<session>`; anchored so no other organisation matches.
 */
const outboxFilter = (orgId: string): Record<string, unknown> => ({
  orderingKey: { $regex: `^(org|user|cp|conversation):${orgId}(:|$)` },
});

/**
 * Models whose `_id` is the organisation's id, with no `orgId` of their own: the control plane's head revision
 * (`cpOrgHeads`). By name, as registered by the build that has it; a build without it has none of its rows.
 */
const ORG_KEYED_MODELS: readonly string[] = ['CpOrgHead'];

const orgKeyedModels = (retained: ReadonlySet<string>): AnyModel[] =>
  ORG_KEYED_MODELS.filter(
    (name) => !retained.has(name) && mongoose.modelNames().includes(name),
  ).map((name) => mongoose.model(name) as AnyModel);

/**
 * Where a model stores its organisation: `orgId`, else the shallowest `<path>.orgId` of a nested object or a single
 * subdocument (citations keep it in `metadata`); null when it names none. Lists of subdocuments are not read: an
 * organisation named inside a list is not the document's own.
 */
export function orgPathOf(schema: {
  paths: Record<string, unknown>;
  singleNestedPaths?: Record<string, unknown>;
}): string | null {
  if ('orgId' in schema.paths) return 'orgId';
  const nested = [
    ...Object.keys(schema.paths),
    ...Object.keys(schema.singleNestedPaths ?? {}),
  ]
    .filter((p) => p.endsWith('.orgId'))
    .sort(
      (a, b) => a.split('.').length - b.split('.').length || a.localeCompare(b),
    );
  return nested[0] ?? null;
}

interface OrgScopedModel {
  model: AnyModel;
  path: string;
}

/** Every registered model that stores the organisation (`orgPathOf`), but the organisation record itself. */
function orgScopedModels(retained: ReadonlySet<string>): OrgScopedModel[] {
  // a retained name no model has would silently retain nothing
  const unknown = [...retained].filter(
    (kind) => !mongoose.modelNames().includes(kind),
  );
  if (unknown.length)
    throw new Error(`retained kinds that name no model: ${unknown.join(', ')}`);
  const scopedModels: OrgScopedModel[] = [];
  for (const model of mongoose
    .modelNames()
    .map((name) => mongoose.model(name))) {
    if (model === Org || retained.has(model.modelName)) continue;
    const path = orgPathOf(model.schema as never);
    if (path !== null) scopedModels.push({ model, path });
  }
  return scopedModels;
}

/** Where a track keeps its progress on the organisation record (dotted paths); the back-off defaults to beside `attempts`. */
export interface OrgEraseProgressPaths {
  requestedAt: string;
  attempts: string;
  zeroCheck: string;
  erasedAt: string;
  residualChecks?: string;
  retryAt?: string;
}

const underErase = (prefix: string): OrgEraseProgressPaths => ({
  requestedAt: `${prefix}.requestedAt`,
  attempts: `${prefix}.attempts`,
  zeroCheck: `${prefix}.zeroCheck`,
  erasedAt: `${prefix}.erasedAt`,
});

const withBackOff = (
  p: OrgEraseProgressPaths,
): Required<OrgEraseProgressPaths> => ({
  residualChecks: p.attempts.replace(/[^.]+$/, 'residualChecks'),
  retryAt: p.attempts.replace(/[^.]+$/, 'retryAt'),
  ...p,
});

export interface MongoOrgEraseOptions {
  /** Progress paths per track: `erase.*` for deleted organisations, `erase.selected.*` unless an edition keeps its own. */
  paths?: Partial<Record<OrgEraseTrack, OrgEraseProgressPaths>>;
  /** Narrows which deleted organisations are due (an edition's own selection is erased by its own task). */
  dueFilter?: Record<string, unknown>;
}

/** Reads a dotted path of a stored record. */
const pathOf = (doc: unknown, path: string): unknown =>
  path
    .split('.')
    .reduce<unknown>(
      (v, k) =>
        v !== null && typeof v === 'object'
          ? (v as Record<string, unknown>)[k]
          : undefined,
      doc,
    );

const deletedOrg = (doc: { _id: unknown; deletedAt?: Date }): DeletedOrg => ({
  id: String(doc._id),
  ...(doc.deletedAt ? { deletedAt: doc.deletedAt } : {}),
});

const scoped = (
  { model, path }: OrgScopedModel,
  orgId: string,
): Record<string, unknown> => {
  const keep = SHARED[model.modelName];
  return keep ? { [path]: orgId, $nor: [keep] } : { [path]: orgId };
};

/** Deletes in batches of ids, so one call never holds a huge delete. */
async function deleteBatched(
  model: AnyModel,
  filter: Record<string, unknown>,
): Promise<number> {
  let removed = 0;
  for (;;) {
    const ids = (
      await model.find(filter, { _id: 1 }).limit(BATCH).lean().exec()
    ).map((d: { _id: unknown }) => d._id);
    if (ids.length === 0) return removed;
    removed += (await model.deleteMany({ _id: { $in: ids } })).deletedCount;
  }
}

export class MongoOrgEraseRepository implements OrgEraseRepository {
  private readonly paths: Record<
    OrgEraseTrack,
    Required<OrgEraseProgressPaths>
  >;
  private readonly dueFilter: Record<string, unknown>;

  constructor(opts: MongoOrgEraseOptions = {}) {
    this.paths = {
      deleted: withBackOff(opts.paths?.deleted ?? underErase('erase')),
      selected: withBackOff(
        opts.paths?.selected ?? underErase('erase.selected'),
      ),
    };
    this.dueFilter = opts.dueFilter ?? {};
  }

  async listDeleted(): Promise<string[]> {
    const rows = await Org.find(
      {
        isDeleted: true,
        pendingCreate: { $ne: true },
        [this.paths.deleted.erasedAt]: { $exists: false },
      },
      { _id: 1 },
    )
      .lean()
      .exec();
    return rows.map((row) => String(row._id));
  }

  async stampMissingDeletedAt(now: Date, limit: number): Promise<number> {
    const ids = (
      await Org.find(
        { isDeleted: true, deletedAt: { $exists: false } },
        { _id: 1 },
      )
        .limit(limit)
        .lean()
        .exec()
    ).map((o) => o._id);
    if (ids.length === 0) return 0;
    const r = await Org.updateMany(
      { _id: { $in: ids }, deletedAt: { $exists: false } },
      { $set: { deletedAt: now } },
    );
    return r.modifiedCount;
  }

  async listUndeactivated(limit: number): Promise<DeletedOrg[]> {
    const rows = await Org.find(
      { isDeleted: true, 'erase.deactivatedAt': { $exists: false } },
      { _id: 1, deletedAt: 1 },
    )
      .sort({ _id: 1 })
      .limit(limit)
      .lean()
      .exec();
    return rows.map(deletedOrg);
  }

  async markDeactivated(orgId: string, at: Date): Promise<void> {
    await Org.updateOne(
      { _id: orgId },
      { $set: { 'erase.deactivatedAt': at } },
      { strict: false },
    );
  }

  async listEraseDue(
    cutoff: Date,
    limit: number,
    now: Date = new Date(),
  ): Promise<DeletedOrg[]> {
    const rows = await Org.find(
      {
        ...this.dueFilter,
        isDeleted: true,
        deletedAt: { $lte: cutoff },
        [this.paths.deleted.erasedAt]: { $exists: false },
        // No retry time, or one that has passed (`$not` also matches a missing field).
        [this.paths.deleted.retryAt]: { $not: { $gt: now } },
      },
      { _id: 1, deletedAt: 1 },
    )
      .sort({ deletedAt: 1 })
      .limit(limit)
      .lean()
      .exec();
    return rows.map(deletedOrg);
  }

  async getProgress(
    orgId: string,
    track: OrgEraseTrack,
  ): Promise<OrgEraseProgress> {
    const doc = await Org.findById(orgId).lean().exec();
    if (!doc) return {};
    const p = this.paths[track];
    const requestedAt = pathOf(doc, p.requestedAt);
    const attempts = pathOf(doc, p.attempts);
    const zeroCheck = pathOf(doc, p.zeroCheck);
    const erasedAt = pathOf(doc, p.erasedAt);
    const residualChecks = pathOf(doc, p.residualChecks);
    const retryAt = pathOf(doc, p.retryAt);
    return {
      ...(requestedAt ? { requestedAt: new Date(requestedAt as Date) } : {}),
      ...(typeof attempts === 'number' ? { attempts } : {}),
      ...(zeroCheck ? { zeroCheck: zeroCheck as OrgZeroCheck } : {}),
      ...(erasedAt ? { erasedAt: new Date(erasedAt as Date) } : {}),
      ...(typeof residualChecks === 'number' ? { residualChecks } : {}),
      ...(retryAt ? { retryAt: new Date(retryAt as Date) } : {}),
    };
  }

  // strict: false so an edition's own progress paths are written even if this build's schema does not declare them.
  async markRequested(
    orgId: string,
    track: OrgEraseTrack,
    at: Date,
    retry: boolean,
  ): Promise<void> {
    const p = this.paths[track];
    await Org.updateOne(
      { _id: orgId },
      {
        $set: { [p.requestedAt]: at },
        ...(retry ? { $inc: { [p.attempts]: 1 } } : {}),
      },
      { strict: false },
    );
  }

  async markChecked(
    orgId: string,
    track: OrgEraseTrack,
    check: OrgZeroCheck,
    scrub: readonly TombstoneField[],
    retryAt?: Date,
  ): Promise<void> {
    const p = this.paths[track];
    const unset = check.ok ? scrub : [p.requestedAt];
    await Org.updateOne(
      { _id: orgId },
      {
        $set: {
          [p.zeroCheck]: check,
          ...(check.ok ? { [p.erasedAt]: check.at } : {}),
          ...(!check.ok && retryAt ? { [p.retryAt]: retryAt } : {}),
        },
        ...(!check.ok && retryAt ? { $inc: { [p.residualChecks]: 1 } } : {}),
        ...(unset.length
          ? { $unset: Object.fromEntries(unset.map((k) => [k, ''])) }
          : {}),
      },
      { strict: false },
    );
  }

  async deleteOrgDocs(
    orgId: string,
    retained: ReadonlySet<string>,
  ): Promise<Record<string, number>> {
    const removed: Record<string, number> = {};
    const note = (kind: string, n: number): void => {
      if (n > 0) removed[kind] = n;
    };
    for (const scopedModel of orgScopedModels(retained)) {
      const { model } = scopedModel;
      note(
        model.modelName,
        await deleteBatched(model, scoped(scopedModel, orgId)),
      );
    }
    for (const model of orgKeyedModels(retained))
      note(
        model.modelName,
        (await model.deleteMany({ _id: orgId })).deletedCount,
      );
    note(
      'outbox',
      await deleteBatched(
        // eslint-disable-next-line @typescript-eslint/no-unnecessary-type-assertion -- the compile without the optional plug-ins needs it
        OutboxEvent as unknown as AnyModel,
        outboxFilter(orgId),
      ),
    );
    note(
      'oauthAgentRegistrationClaimed',
      // eslint-disable-next-line @typescript-eslint/no-unnecessary-type-assertion -- the compile without the optional plug-ins needs it
      await deleteBatched(OAuthAgentRegistration as unknown as AnyModel, {
        claimedOrgId: orgId,
      }),
    );
    return removed;
  }

  async countOrgDocs(
    orgId: string,
    retained: ReadonlySet<string>,
  ): Promise<Record<string, number>> {
    const counts: Record<string, number> = {};
    const note = (kind: string, n: number): void => {
      if (n > 0) counts[kind] = n;
    };
    for (const scopedModel of orgScopedModels(retained)) {
      const { model } = scopedModel;
      note(
        model.modelName,
        await model.countDocuments(scoped(scopedModel, orgId)),
      );
    }
    for (const model of orgKeyedModels(retained))
      note(model.modelName, await model.countDocuments({ _id: orgId }));
    note('outbox', await OutboxEvent.countDocuments(outboxFilter(orgId)));
    note(
      'oauthAgentRegistrationClaimed',
      await OAuthAgentRegistration.countDocuments({ claimedOrgId: orgId }),
    );
    return counts;
  }

  async listUserEmails(orgId: string): Promise<string[]> {
    const rows = await Users.find({ orgId }, { email: 1 }).lean().exec();
    return rows.map((r) => r.email).filter((e): e is string => Boolean(e));
  }
}
