import mongoose, { Schema, type Model } from 'mongoose';

/**
 * A record a redaction of the org's conversations was requested for (`redactRecordText` writes it before it clears any
 * text), by `<org>/<record>`. In an org whose graph holds no record any more, the deleted-record sweep redacts again only
 * these records.
 */
export interface IRedactedRecord {
  _id: string;
  orgId: mongoose.Types.ObjectId;
  recordId: string;
  at: Date;
}

const redactedRecordSchema = new Schema<IRedactedRecord>(
  {
    _id: { type: String, required: true },
    orgId: { type: Schema.Types.ObjectId, required: true },
    recordId: { type: String, required: true },
    at: { type: Date, required: true },
  },
  { versionKey: false, collection: 'redactedRecords' },
);

// The org's rows, for removing them with the org.
redactedRecordSchema.index({ orgId: 1 });

export const RedactedRecord: Model<IRedactedRecord> =
  mongoose.model<IRedactedRecord>('RedactedRecord', redactedRecordSchema);
