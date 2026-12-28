import { Document, Schema, Types, Model } from 'mongoose';
import { attachMembershipEndHooks } from '../../../libs/utils/session-end-hooks';
import mongoose from 'mongoose';
import { jurisdictions } from '../../../libs/utils/juridiction.utils';

import { Address } from '../../../libs/utils/address.utils';
import { generateUniqueSlug } from '../../../libs/repositories/slug/mongo';
import type { UserPurgeState } from '../../../libs/repositories/user/types';
import {
  applyServiceAccountRules,
  serviceAccountFields,
  UserKind,
} from './service-account.rules';

export {
  applyServiceAccountRules,
  serviceAccountFields,
  userKinds,
} from './service-account.rules';
export type {
  ServiceAccountRuleFields,
  UserKind,
} from './service-account.rules';

export const userRoles = ['admin', 'member'] as const;
export type UserRole = (typeof userRoles)[number];

export interface User extends Document, Address {
  slug?: string;
  orgId: Types.ObjectId;
  fullName?: string;
  firstName?: string;
  lastName?: string;
  middleName?: string;
  email: string;
  mobile?: string;
  hasLoggedIn?: boolean;
  designation?: string;
  /** The screen language the person chose for their account (an app language code). */
  language?: string;
  /** How the person wants the assistant to answer them (free text, at most 1,000 characters). */
  personalInstructions?: string;
  kind?: UserKind;
  /** Free text explaining what a service account is for. Unused for humans. */
  description?: string;
  /**
   * Suspends the account without deleting it: tokens stop working and no
   * session can be issued, but the record, its group memberships and its
   * permission-graph node all survive so it can be switched back on.
   */
  isDisabled?: boolean;
  /**
   * Marks a service account an earlier version was still bringing back when it
   * stopped. Nothing sets it now; an account that carries it stays unusable,
   * because its old tokens may not have been revoked.
   */
  restoreOpId?: string;
  /** Org privilege: admin | member (replaces membership in type=admin UserGroup) */
  role?: UserRole;
  address?: Address;
  isDeleted?: boolean;
  deletedBy?: string;
  /** When the account was removed; the purge erases it once the grace window has passed. */
  deletedAt?: Date;
  /** Progress of the account's permanent erasure (`userPurge`). */
  purge?: UserPurgeState;
  /** The default chat's coding engine (ENGPICK): an engine kind or `none`; absent: the org's default. */
  codingEngine?: string;
  /** The person turned their own agent memory off; absent: on. */
  harnessMemoryOff?: boolean;
  /** Agents the person did not author that may read their memory, each for the version they said yes to. */
  harnessMemoryAgents?: Array<{
    agentKey: string;
    definitionVersion: number;
    /** Epoch milliseconds, UTC. */
    grantedAt: number;
  }>;
  /** The hold for custom sources and its two lives (`libs/repositories/user/push-hold.ts`). Written by the repositories only. */
  pushHold?: string;
  pushLife?: string;
  pushClosedLife?: string;
  /** The address the hold was decided for. */
  pushAddress?: string;
}

export const userSchema = new Schema<User>(
  {
    slug: { type: String, unique: true },
    orgId: { type: Schema.Types.ObjectId, ref: 'orgs', required: true },
    fullName: { type: String, trim: true },
    firstName: { type: String, trim: true },
    lastName: { type: String, trim: true },
    middleName: { type: String, trim: true },
    email: {
      type: String,
      required: [true, 'Email required'],
      lowercase: true,
      unique: true,
    },
    mobile: { type: String },
    hasLoggedIn: { type: Boolean, default: false },
    designation: { type: String, trim: true },
    language: { type: String },
    personalInstructions: { type: String, maxlength: 1000 },
    ...serviceAccountFields,
    role: {
      type: String,
      enum: userRoles,
      default: 'member',
    },
    address: {
      type: {
        addressLine1: { type: String },
        city: { type: String },
        state: { type: String },
        postCode: { type: String },
        country: { type: String, enum: Object.values(jurisdictions) },
      },
    },
    isDeleted: { type: Boolean, default: false },
    deletedBy: { type: String },
    deletedAt: { type: Date },
    purge: {
      type: {
        _id: false,
        requestedAt: { type: Number },
        attempts: { type: Number },
        lastError: { type: String },
        heirUserId: { type: String },
        handedOverProjects: { type: [String], default: undefined },
        heirProjectRoles: {
          type: [{ _id: false, projectId: String, role: String }],
          default: undefined,
        },
        deleteData: { type: Boolean },
        restoredAt: { type: Number },
        retriedAnswerAt: { type: Number },
      },
      default: undefined,
    },
    codingEngine: { type: String, maxlength: 64 },
    harnessMemoryOff: { type: Boolean },
    harnessMemoryAgents: {
      type: [
        {
          _id: false,
          agentKey: { type: String, required: true, maxlength: 128 },
          definitionVersion: { type: Number, required: true },
          grantedAt: { type: Number, required: true },
        },
      ],
      default: undefined,
    },
    pushHold: { type: String, select: false },
    pushLife: { type: String, select: false },
    pushClosedLife: { type: String, select: false },
    pushAddress: { type: String, lowercase: true, select: false },
  },
  { timestamps: true },
);

// The bare `@` list (`listOrgMembers`) reads one org's members by name, a few at a time: walked in this order, it
// stops after the few it shows instead of sorting the whole org in memory for every new chat.
userSchema.index({ orgId: 1, fullName: 1, _id: 1 });
// who gave an address up without a note (`givenUpAmong`)
userSchema.index({ orgId: 1, pushAddress: 1 });
userSchema.index(
  { orgId: 1, deletedAt: 1 },
  { name: 'purge_due', partialFilterExpression: { isDeleted: true } },
);

userSchema.pre<User>('save', async function () {
  // Mongoose 9: async hooks signal failure by throwing, with no next callback.
  if (!this.slug) {
    this.slug = await generateUniqueSlug('User');
  }
});

applyServiceAccountRules(userSchema);

attachMembershipEndHooks(userSchema);

export const Users: Model<User> =
  (mongoose.models['users'] as Model<User>) ||
  mongoose.model<User>('users', userSchema, 'users');
