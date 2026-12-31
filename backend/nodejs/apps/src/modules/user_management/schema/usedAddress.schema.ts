import mongoose, { Model, Schema, Types } from 'mongoose';

/** An address an account of the organisation once had and gave up, or has, as a keyed hash (`repositories/used-address`). */
export interface IUsedAddress {
  orgId: Types.ObjectId;
  addressHash: string;
  /** Whose it was when a custom source first asked; absent once somebody gave it up. */
  accountId?: Types.ObjectId;
}

const usedAddressSchema = new Schema<IUsedAddress>(
  {
    orgId: { type: Schema.Types.ObjectId, ref: 'orgs', required: true },
    addressHash: { type: String, required: true },
    accountId: { type: Schema.Types.ObjectId, ref: 'users' },
  },
  { timestamps: true },
);
usedAddressSchema.index({ orgId: 1, addressHash: 1 }, { unique: true });

export const UsedAddress: Model<IUsedAddress> = mongoose.model<IUsedAddress>(
  'usedAddress',
  usedAddressSchema,
  'usedAddresses',
);
