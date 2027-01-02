import mongoose, { Schema, Types } from 'mongoose';

/** A definition as `checkStored` gave it back; only the repository reads or writes one. */
type StoredDefinition = object;

export interface IDashboardVersion {
  version: number;
  definition: StoredDefinition;
  savedBy: Types.ObjectId | null;
  savedAt: Date;
}

export interface IDashboardShare {
  principalType: 'user';
  principalId: string;
  sharedBy: Types.ObjectId | null;
  sharedAt: Date;
  shareId?: string;
}

export interface IDashboardHandOver {
  /** Null once they are erased. */
  userId: Types.ObjectId | null;
  at: Date;
}

export interface IDashboardDocument {
  orgId: Types.ObjectId;
  ownerUserId: Types.ObjectId;
  version: number;
  shareRevision: number;
  /** The number the next new tile gets. Outside the definition, so that no edit can wind it back. */
  nextTile: number;
  definition: StoredDefinition;
  savedBy: Types.ObjectId | null;
  savedAt: Date;
  /** Earlier versions, the newest last. */
  versions: IDashboardVersion[];
  shares: IDashboardShare[];
  /** When who reads it last changed. */
  sharesChangedAt?: Date;
  /** The administrator who took every reader off, and when. Both go once it is shared again, the first also once they are erased. */
  sharingStoppedBy?: Types.ObjectId;
  sharingStoppedAt?: Date;
  /** Who had it before, the latest last. */
  handOvers: IDashboardHandOver[];
  repeatKey?: string;
  /** SHA-256 of the definition the key was used for. */
  repeatDigest?: string;
  /** Which of the places of the person who made it this is; gone once it is handed over. No two have the same. */
  place?: number;
  /** Set while nothing may show it: it goes then, unless it is opened before. */
  pendingUntil?: Date;
  createdAt: Date;
}

const person = { type: Schema.Types.ObjectId, default: null };
const definition = { type: Schema.Types.Mixed, required: true };

/**
 * One document for each dashboard, so that every change of one is a single write. Every path that can hold a person's id is
 * in the table of the erase test (tests/stores/contract/dashboard.contract.ts), and so in `erasePerson`.
 */
const dashboardSchema = new Schema<IDashboardDocument>(
  {
    orgId: { type: Schema.Types.ObjectId, required: true },
    ownerUserId: { type: Schema.Types.ObjectId, required: true },
    version: { type: Number, required: true },
    shareRevision: { type: Number, required: true },
    nextTile: { type: Number, required: true },
    definition,
    savedBy: person,
    savedAt: { type: Date, required: true },
    versions: [
      {
        _id: false,
        version: { type: Number, required: true },
        definition,
        savedBy: person,
        savedAt: { type: Date, required: true },
      },
    ],
    shares: [
      {
        _id: false,
        principalType: { type: String, enum: ['user'], required: true },
        principalId: { type: String, required: true },
        sharedBy: person,
        sharedAt: { type: Date, required: true },
        shareId: String,
      },
    ],
    sharesChangedAt: Date,
    sharingStoppedBy: { type: Schema.Types.ObjectId },
    sharingStoppedAt: Date,
    handOvers: [
      {
        _id: false,
        userId: person,
        at: { type: Date, required: true },
      },
    ],
    repeatKey: { type: String, maxlength: 200 },
    repeatDigest: String,
    place: { type: Number, min: 1 },
    pendingUntil: { type: Date, index: { expireAfterSeconds: 0 } },
    createdAt: { type: Date, required: true },
  },
  { versionKey: false, minimize: false },
);

// "My dashboards", last saved first.
dashboardSchema.index({ orgId: 1, ownerUserId: 1, savedAt: -1, _id: -1 });
dashboardSchema.index(
  { orgId: 1, ownerUserId: 1, repeatKey: 1 },
  { unique: true, partialFilterExpression: { repeatKey: { $type: 'string' } } },
);
dashboardSchema.index(
  { orgId: 1, ownerUserId: 1, place: 1 },
  { unique: true, partialFilterExpression: { place: { $gte: 1 } } },
);
// What is shared with somebody, last saved first: their list is put together from this index and the first.
dashboardSchema.index({
  orgId: 1,
  'shares.principalId': 1,
  savedAt: -1,
  _id: -1,
});
// Where a person's id can be besides the owner: a give-back and an erase look there without reading every dashboard.
dashboardSchema.index({ orgId: 1, 'handOvers.userId': 1 });
dashboardSchema.index({ orgId: 1, 'shares.sharedBy': 1 });
dashboardSchema.index({ orgId: 1, 'versions.savedBy': 1 });
dashboardSchema.index({ orgId: 1, savedBy: 1 });
dashboardSchema.index({ orgId: 1, sharingStoppedBy: 1 });

export const Dashboard = mongoose.model<IDashboardDocument>(
  'dashboard',
  dashboardSchema,
  'dashboards',
);
