import mongoose, { Schema, Document, Model, Types } from 'mongoose';
import { markSessionEndingActivities } from '../../../libs/utils/session-ended-marker';
import { afterCommit } from '../../../libs/utils/transaction-follow-up';
import {
  ensureSessionClock,
  sessionEndNow,
} from '../../../libs/utils/session-clock';
import {
  ACCOUNT_CHANGES,
  SESSION_INVALIDATING_ACTIVITIES,
  USER_ACTIVITY_TYPES,
  USER_LOGIN_MODES,
  isAccountChange,
  type UserActivityType,
  type UserLoginMode,
} from '../../../libs/utils/userActivities.utils';

// 🔹 Define TypeScript Interfaces
export interface IUserActivity extends Document {
  email: string;
  userId: Types.ObjectId;
  orgId?: Types.ObjectId;
  activityType: UserActivityType;
  loginMode?: UserLoginMode;
  ipAddress: string;
  isDeleted?: boolean;
  /** See the schema. */
  holdsDone?: boolean;
  createdAt?: Date;
  updatedAt?: Date;
}

// 🔹 Define Mongoose Schema
const UserActivitySchema = new Schema<IUserActivity>(
  {
    email: {
      type: String,
      lowercase: true,
    },
    userId: {
      type: Schema.Types.ObjectId,
      ref: 'users',
    },
    orgId: {
      type: Schema.Types.ObjectId,
      ref: 'orgs',
    },
    // Both lists come from the utils, so a type or mode written there is never refused here (R46FIX-1).
    activityType: {
      type: String,
      enum: [...USER_ACTIVITY_TYPES],
      required: true,
    },
    loginMode: {
      type: String,
      enum: [...USER_LOGIN_MODES],
    },
    ipAddress: {
      type: String,
      required: true,
    },
    isDeleted: {
      type: Boolean,
      default: false,
    },
    // On the entry of an account removed, switched off or back on: the holds that go with it are written (`user/push-hold.ts`). This
    // release writes them itself, so its entries say so from the insert on. An entry without it is an older release's, for the pass
    // in older-changes.service.ts.
    holdsDone: {
      type: Boolean,
      default(this: { activityType?: string }): boolean | undefined {
        return isAccountChange(this.activityType ?? '') ? true : undefined;
      },
    },
  },
  { timestamps: true },
);

// Every authenticated request looks up the caller's latest session-ending
// activity: equality on userId, orgId and isDeleted, activityType in a set,
// newest createdAt first. Without this each lookup scanned the collection.
UserActivitySchema.index(
  { userId: 1, orgId: 1, isDeleted: 1, activityType: 1, createdAt: -1 },
  { name: 'session_ending_activity_lookup' },
);

// The start-up rewrite of session-end records reads one organisation's entries in person order, newest first (equality on orgId,
// then userId and createdAt in index order), so a page stops after its people. Cost: one more index entry per activity written
// (four fields, about the size of the lookup index above), and a build when the index is first created.
UserActivitySchema.index(
  { orgId: 1, userId: 1, createdAt: -1, _id: -1 },
  { name: 'org_session_ending_scan' },
);

// A session-ending activity is timed by the shared session clock (not this instance's own), because a session has ended when
// such a time is at or after its start, and the start was stamped by whichever instance signed the person in.
UserActivitySchema.pre('validate', async function () {
  if (
    this.isNew &&
    this.createdAt === undefined &&
    (SESSION_INVALIDATING_ACTIVITIES as readonly string[]).includes(
      this.activityType,
    )
  ) {
    await ensureSessionClock();
    this.createdAt = new Date(sessionEndNow());
  }
});

// Every write of a session-ending activity (sign-out, password or role change, lock, deletion...) is also recorded
// where the Python services read it, so they apply it at once.
// Inside a transaction that happens at its commit: a rolled-back write leaves no record.
UserActivitySchema.post('save', async function (doc: IUserActivity) {
  await afterCommit(doc.$session(), () => markSessionEndingActivities([doc]));
});
UserActivitySchema.post('insertMany', async function (docs) {
  const written = docs as unknown as IUserActivity[];
  await afterCommit(written[0]?.$session(), () =>
    markSessionEndingActivities(written),
  );
});

// The retention purge walks each organisation's rows by id.
UserActivitySchema.index(
  { orgId: 1, _id: 1 },
  { name: 'activity_org_retention_walk' },
);

// What an older release changed and nobody has looked at yet: the pass asks every minute and mostly finds nothing. Entries of account
// changes only, so sign-ins cost nothing here.
UserActivitySchema.index(
  { holdsDone: 1, orgId: 1, _id: 1 },
  {
    name: 'account_change_without_holds',
    partialFilterExpression: {
      activityType: { $gte: ACCOUNT_CHANGES.first, $lte: ACCOUNT_CHANGES.last },
    },
  },
);

// 🔹 Ensure Validation Runs on `findOneAndUpdate`
UserActivitySchema.pre('findOneAndUpdate', function () {
  this.setOptions({ runValidators: true });
});

// 🔹 Create and Export Mongoose Model
export const UserActivities: Model<IUserActivity> =
  mongoose.model<IUserActivity>(
    'userActivities',
    UserActivitySchema,
    'userActivities',
  );
