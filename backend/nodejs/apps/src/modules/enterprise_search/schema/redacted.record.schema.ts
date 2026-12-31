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
  /** The `CURRENT_REDACTION_VERSION` its redaction finished at; absent while it is unfinished. */
  version?: number;
  /** When it finished. */
  doneAt?: Date;
  /** The request that reached it last: only that request's caller marks it finished. */
  request?: string;
}

const redactedRecordSchema = new Schema<IRedactedRecord>(
  {
    _id: { type: String, required: true },
    orgId: { type: Schema.Types.ObjectId, required: true },
    recordId: { type: String, required: true },
    at: { type: Date, required: true },
    version: { type: Number },
    doneAt: { type: Date },
    request: { type: String },
  },
  { versionKey: false, collection: 'redactedRecords' },
);

// The org's rows, for removing them with the org, and in record order for the sweep of unfinished ones.
redactedRecordSchema.index({ orgId: 1, recordId: 1 });
// The check before each agent run (`redactionsSince`): whether any row is unfinished, or finished a moment ago. The rows
// are kept for good, so without it the check grows with every record ever deleted.
redactedRecordSchema.index({ orgId: 1, version: 1, doneAt: 1 });

export const RedactedRecord: Model<IRedactedRecord> =
  mongoose.model<IRedactedRecord>('RedactedRecord', redactedRecordSchema);
