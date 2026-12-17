import mongoose, { Schema, type Model } from 'mongoose';

/**
 * A citation's verification row (`libs/repositories/citation-verification`), by `<orgId>:<citationId>`. Ids, a status,
 * the source revision and which checks passed: no text of the citation or its source.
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
}

const citationVerificationSchema = new Schema<ICitationVerification>(
  {
    _id: { type: String, required: true },
    orgId: { type: String, required: true },
    citationId: { type: String, required: true },
    status: { type: String, required: true },
    lastVerifiedAt: { type: Date, default: null },
    verifiedRevision: { type: String, default: null },
    checks: {
      type: [{ _id: false, step: String, passed: Boolean }],
      default: [],
    },
    policy: {
      _id: false,
      mode: { type: String, required: true },
      maxAgeMs: { type: Number, default: null },
    },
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
