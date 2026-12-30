import { Model, Schema } from 'mongoose';
import { harnessModel } from '../../schema/harness-model.schema';

/**
 * One row per record whose text a run's journal events hold (the journal's record index), written in the append's
 * transaction. `_id` is org, record, stream and run joined by NUL.
 */
export interface JournalRecordRefDocument {
  _id: string;
  orgId: string;
  recordId: string;
  sessionId: string;
  streamId: string;
  runId: string;
  lastSeq: number;
}

export const RECORD_REFS_BY_RECORD_INDEX = 'org_record';
export const RECORD_REFS_BY_SESSION_INDEX = 'org_session';

const journalRecordRefSchema = new Schema<JournalRecordRefDocument>(
  {
    _id: { type: String, required: true },
    orgId: { type: String, required: true },
    recordId: { type: String, required: true },
    sessionId: { type: String, required: true },
    streamId: { type: String, required: true },
    runId: { type: String, default: '' },
    lastSeq: { type: Number, required: true },
  },
  { collection: 'agentJournalRecordRefs', versionKey: false, autoIndex: false },
);
journalRecordRefSchema.index(
  { orgId: 1, recordId: 1, streamId: 1 },
  { name: RECORD_REFS_BY_RECORD_INDEX },
);
journalRecordRefSchema.index(
  { orgId: 1, sessionId: 1 },
  { name: RECORD_REFS_BY_SESSION_INDEX },
);

export const AgentJournalRecordRefModel: Model<JournalRecordRefDocument> =
  harnessModel<JournalRecordRefDocument>(
    'AgentJournalRecordRef',
    journalRecordRefSchema,
  );

export const recordRefId = (
  orgId: string,
  ref: { recordId: string; streamId: string; runId: string },
): string => [orgId, ref.recordId, ref.streamId, ref.runId].join('\u0000');
