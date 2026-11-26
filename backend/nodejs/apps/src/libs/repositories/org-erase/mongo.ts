import mongoose from 'mongoose';
import { Org } from '../../../modules/user_management/schema/org.schema';
import { Users } from '../../../modules/user_management/schema/users.schema';
import { OAuthAgentRegistration } from '../../../modules/oauth_provider/schema/oauth.agent_registration.schema';
import { FIRST_PARTY_DEVICE_CLIENT_ID } from '../../../modules/oauth_provider/constants/constants';
import { OutboxEvent } from '../outbox/schema/outbox.schema';
import type { OrgEraseRepository, OrgEraseRow } from './types';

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

/** Outbox rows are keyed `user:<org>:<user>` or `org:<org>`; anchored so no other organisation matches. */
const outboxFilter = (orgId: string): Record<string, unknown> => ({
  orderingKey: { $regex: `^(org|user):${orgId}(:|$)` },
});

/** Every registered model that stores the organisation under `orgId`, but the organisation record itself. */
function orgScopedModels(retained: ReadonlySet<string>): AnyModel[] {
  return mongoose
    .modelNames()
    .map((name) => mongoose.model(name))
    .filter(
      (model) =>
        model !== Org &&
        !retained.has(model.modelName) &&
        'orgId' in model.schema.paths,
    );
}

const row = (doc: unknown): OrgEraseRow => {
  const r = doc as Record<string, unknown>;
  return { ...r, _id: String(r._id) } as OrgEraseRow;
};

const scoped = (model: AnyModel, orgId: string): Record<string, unknown> => {
  const keep = SHARED[model.modelName];
  return keep ? { orgId, $nor: [keep] } : { orgId };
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

  async listUndeactivated(limit: number): Promise<OrgEraseRow[]> {
    const rows = await Org.find({
      isDeleted: true,
      'erase.deactivatedAt': { $exists: false },
    })
      .sort({ _id: 1 })
      .limit(limit)
      .lean()
      .exec();
    return rows.map(row);
  }

  async listEraseDue(
    cutoff: Date,
    filter: Record<string, unknown>,
    limit: number,
  ): Promise<OrgEraseRow[]> {
    const rows = await Org.find({
      ...filter,
      isDeleted: true,
      deletedAt: { $lte: cutoff },
      'erase.erasedAt': { $exists: false },
    })
      .sort({ deletedAt: 1 })
      .limit(limit)
      .lean()
      .exec();
    return rows.map(row);
  }

  async getOrg(orgId: string): Promise<OrgEraseRow | null> {
    const doc = await Org.findById(orgId).lean().exec();
    return doc ? row(doc) : null;
  }

  async updateOrg(
    orgId: string,
    change: {
      set?: Record<string, unknown>;
      unset?: string[];
      inc?: Record<string, number>;
    },
  ): Promise<void> {
    const update: Record<string, unknown> = {};
    if (change.set && Object.keys(change.set).length) update.$set = change.set;
    if (change.unset?.length)
      update.$unset = Object.fromEntries(change.unset.map((p) => [p, '']));
    if (change.inc && Object.keys(change.inc).length) update.$inc = change.inc;
    if (Object.keys(update).length === 0) return;
    // strict: false so an edition's own state paths are written even if this build's schema does not declare them.
    await Org.updateOne({ _id: orgId }, update, { strict: false });
  }

  async deleteOrgDocs(
    orgId: string,
    retained: ReadonlySet<string>,
  ): Promise<Record<string, number>> {
    const removed: Record<string, number> = {};
    const note = (kind: string, n: number): void => {
      if (n > 0) removed[kind] = n;
    };
    for (const model of orgScopedModels(retained)) {
      note(model.modelName, await deleteBatched(model, scoped(model, orgId)));
    }
    note('outbox', await deleteBatched(OutboxEvent, outboxFilter(orgId)));
    note(
      'oauthAgentRegistrationClaimed',
      await deleteBatched(OAuthAgentRegistration, { claimedOrgId: orgId }),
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
    for (const model of orgScopedModels(retained)) {
      note(model.modelName, await model.countDocuments(scoped(model, orgId)));
    }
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
