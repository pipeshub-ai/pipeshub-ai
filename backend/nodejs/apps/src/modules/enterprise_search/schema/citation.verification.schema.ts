import mongoose, { Schema, type Model } from 'mongoose';
import {
  CITATION_VERIFICATION_STATUSES,
  VERIFICATION_POLICY_MODES,
  VERIFICATION_STEPS,
} from '../../../libs/repositories/citation-verification/types';

/**
 * A citation's verification row (`libs/repositories/citation-verification`), by `<orgId>:<citationId>`. Ids, a status,
 * the source revision, which checks passed and the latest attempt: no text of the citation or its source. The value
 * sets match the PostgreSQL CHECKs (`conversation_0015`).
 */
export interface ICitationVerification {
  _id: string;
  orgId: string;
  citationId: string;
  status: string;
  lastVerifiedAt: Date | null;
  verifiedRevision: string | null;
  checks: Array<{ step: string; passed: boolean }>;
  policy: { mode: string; maxAgeMs: number | null };
  lastAttemptAt: Date | null;
  lastAttemptStatus: string | null;
  version: number;
}

const ATTEMPT_STATUSES = CITATION_VERIFICATION_STATUSES.filter(
  (s) => s !== 'unverified',
);

const citationVerificationSchema = new Schema<ICitationVerification>(
  {
    _id: { type: String, required: true },
    orgId: { type: String, required: true },
    citationId: { type: String, required: true },
    status: {
      type: String,
      required: true,
      enum: [...CITATION_VERIFICATION_STATUSES],
    },
    lastVerifiedAt: { type: Date, default: null },
    verifiedRevision: { type: String, default: null },
    checks: {
      type: [
        {
          _id: false,
          step: { type: String, enum: [...VERIFICATION_STEPS] },
          passed: Boolean,
        },
      ],
      default: [],
    },
    policy: {
      _id: false,
      mode: {
        type: String,
        required: true,
        enum: [...VERIFICATION_POLICY_MODES],
      },
      maxAgeMs: { type: Number, default: null, min: 0 },
    },
    lastAttemptAt: { type: Date, default: null },
    lastAttemptStatus: {
      type: String,
      default: null,
      enum: [...ATTEMPT_STATUSES, null],
    },
    version: { type: Number, required: true, min: 1 },
  },
  { versionKey: false, collection: 'citationVerifications' },
);

// The org's rows, for removing them with the org.
citationVerificationSchema.index({ orgId: 1 });

export const CitationVerificationModel: Model<ICitationVerification> =
  mongoose.model<ICitationVerification>(
    'CitationVerification',
    citationVerificationSchema,
  );
