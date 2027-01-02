import mongoose, { Schema, Types } from 'mongoose';
import {
  PIN_KINDS,
  type PinKind,
} from '../../../libs/repositories/item-pin/types';

export interface IItemPinDocument {
  orgId: Types.ObjectId;
  userId: Types.ObjectId;
  kind: PinKind;
  itemId: string;
  pinnedAt: Date;
  /** Which of the person's places this pin takes; no two have the same. */
  place: number;
}

const itemPinSchema = new Schema<IItemPinDocument>(
  {
    orgId: { type: Schema.Types.ObjectId, required: true },
    userId: { type: Schema.Types.ObjectId, required: true },
    kind: { type: String, enum: PIN_KINDS, required: true },
    itemId: { type: String, required: true, maxlength: 128 },
    pinnedAt: { type: Date, required: true },
    place: { type: Number, min: 1, required: true },
  },
  { versionKey: false },
);

// One pin for each person and item; a person's list and their erase are read through it too.
itemPinSchema.index(
  { orgId: 1, userId: 1, kind: 1, itemId: 1 },
  { unique: true },
);
itemPinSchema.index({ orgId: 1, userId: 1, place: 1 }, { unique: true });

export const ItemPin = mongoose.model<IItemPinDocument>(
  'itemPin',
  itemPinSchema,
  'item_pins',
);
