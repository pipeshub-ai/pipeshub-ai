import { Address } from '../../../libs/utils/address.utils';
import { attachOrgRemovalHooks } from '../../../libs/utils/session-end-hooks';
import { generateUniqueSlug } from '../../../libs/repositories/slug/mongo';
import mongoose, { Document, Schema, Model } from 'mongoose';

// Define the interface for Org Document

export type AccountType = 'individual' | 'business';

export interface OrgEraseProgress {
  deactivatedAt?: Date;
  requestedAt?: Date;
  attempts?: number;
  zeroCheck?: { at: Date; ok: boolean; residual: Record<string, number> };
  erasedAt?: Date;
  residualChecks?: number;
  retryAt?: Date;
}
export interface IOrg extends Document {
  slug: string;
  registeredName: string;
  shortName?: string;
  domain: string;
  contactEmail: string;
  accountType:AccountType;
  phoneNumber?: string;
  permanentAddress?: Address;
  isDeleted: boolean;
  /** Set while createWithAdmin writes the organisation (it is also `isDeleted`); a row that keeps it is a create that failed. */
  pendingCreate?: boolean;
  deletedByUser?: string;
  /** When the org was deleted; its data is erased once the grace window (`softDeleteGraceDays`) has passed. */
  deletedAt?: Date;
  /** Progress of the erase after delete; `erasedAt` set means only this tombstone is left. */
  erase?: OrgEraseProgress;
  onBoardingStatus : string;
  /** Where the signup came from: a `ref` tag, or `direct`. */
  signupChannel?: string;
  /** For a `direct` signup, the referring site's domain, if any. */
  signupReferrerDomain?: string;
  /** Written during admin demotion txns to serialize last-admin checks. */
  adminRoleGuardAt?: Date;
  adminRoleGuardSeq?: number;
  /** Held by one admin-role change at a time on a standalone MongoDB (no transactions to serialise them). */
  adminRoleLease?: { holder: string; until: Date };
  /** The default chat's coding engine for the org (ENGPICK); absent: none. */
  defaultCodingEngine?: string;
  /** DEEPROUTE: false when the org turned off handing long work to the coding engine on its own; absent: on. */
  codingEngineAutoRoute?: boolean;
  /** Set before the first custom source is made and kept: whoever comes back is then closed in the graph first. */
  hadCustomSource?: boolean;
}

const orgSchema = new Schema<IOrg>(
  {
    slug: { type: String, unique: true },
    registeredName: {
      type: String,
      validate: {
        // `this` is the document on save and the Query for update validators.
        validator: function (this: unknown, value: string) {
          const { accountType } = this as { accountType?: string };
          // Required only when accountType is 'business'
          return accountType === 'business' ? !!value : true;
        },
        message: 'Registered Name is required for business accounts',
      },
    },
    shortName: {
      type: String,
    },
    domain: { type: String, required: true },
    contactEmail: {
      type: String,
      required: [true, 'Email required'],
      lowercase: true,
    },
    accountType: {
      type: String,
      required: true,
      enum: ['individual', 'business'], // Ensuring only valid values
    },
    phoneNumber: {
      type: String,
    },
    permanentAddress: {
      type: {
        addressLine1: { type: String },
        city: { type: String },
        state: { type: String },
        postCode: { type: String },
        country: { type: String, },
      },
    },
    onBoardingStatus : {
      type : String,
      enum: ['configured', 'notConfigured','skipped'], 

    },
    signupChannel: { type: String },
    signupReferrerDomain: { type: String },
    isDeleted: { type: Boolean, default: false },
    pendingCreate: { type: Boolean },
    deletedByUser: { type: String },
    deletedAt: { type: Date },
    erase: {
      type: {
        deactivatedAt: { type: Date },
        requestedAt: { type: Date },
        attempts: { type: Number },
        zeroCheck: { type: Schema.Types.Mixed },
        erasedAt: { type: Date },
        residualChecks: { type: Number },
        retryAt: { type: Date },
      },
      default: undefined,
    },
    adminRoleGuardAt: { type: Date },
    adminRoleGuardSeq: { type: Number },
    adminRoleLease: {
      type: { holder: { type: String }, until: { type: Date } },
      default: undefined,
    },
    defaultCodingEngine: { type: String, maxlength: 64 },
    codingEngineAutoRoute: { type: Boolean },
    hadCustomSource: { type: Boolean, select: false },
  },
  { timestamps: true },
);

orgSchema.pre<IOrg>('save', async function () {
  // Mongoose 9: async hooks signal failure by throwing, with no next callback.
  if (!this.slug) {
    this.slug = await generateUniqueSlug('Org');
  }
});

attachOrgRemovalHooks(orgSchema);

export const Org: Model<IOrg> =
  (mongoose.models['org'] as Model<IOrg>) ||
  mongoose.model<IOrg>('org', orgSchema, 'org');
