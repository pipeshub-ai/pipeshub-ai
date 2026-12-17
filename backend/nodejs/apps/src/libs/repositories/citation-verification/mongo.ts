import {
  CitationVerificationModel,
  type ICitationVerification,
} from '../../../modules/enterprise_search/schema/citation.verification.schema';
import type { CitationVerification, CitationVerificationWriter } from './types';

const DUPLICATE_KEY = 11000;

const rowId = (orgId: string, citationId: string): string =>
  `${orgId}:${citationId}`;

const verificationOf = (doc: ICitationVerification): CitationVerification => ({
  citationId: doc.citationId,
  status: doc.status as CitationVerification['status'],
  lastVerifiedAt: doc.lastVerifiedAt ?? null,
  verifiedRevision: doc.verifiedRevision ?? null,
  checks: doc.checks.map((c) => ({
    step: c.step as CitationVerification['checks'][number]['step'],
    passed: c.passed,
  })),
  policy: {
    mode: doc.policy.mode as CitationVerification['policy']['mode'],
    maxAgeMs: doc.policy.maxAgeMs ?? null,
  },
});

/** `citationVerifications`, by `<orgId>:<citationId>`. */
export class MongoCitationVerificationStore implements CitationVerificationWriter {
  async getVerifications(
    orgId: string,
    citationIds: readonly string[],
  ): Promise<Map<string, CitationVerification>> {
    if (citationIds.length === 0) return new Map();
    const docs = await CitationVerificationModel.find({
      _id: { $in: [...new Set(citationIds)].map((id) => rowId(orgId, id)) },
      orgId,
    }).lean();
    return new Map(docs.map((d) => [d.citationId, verificationOf(d)]));
  }

  async recordVerification(
    orgId: string,
    result: CitationVerification,
    previousRevision: string | null,
  ): Promise<boolean> {
    const at = result.lastVerifiedAt;
    const filter = {
      _id: rowId(orgId, result.citationId),
      orgId,
      // null also matches a row not written yet: the upsert then creates it
      verifiedRevision: previousRevision,
      // a check that read its source before the stored one is the slower: it loses
      ...(at === null
        ? { lastVerifiedAt: null }
        : {
            $or: [{ lastVerifiedAt: null }, { lastVerifiedAt: { $lte: at } }],
          }),
    };
    const set = {
      orgId,
      citationId: result.citationId,
      status: result.status,
      lastVerifiedAt: at,
      verifiedRevision: result.verifiedRevision,
      checks: result.checks.map(({ step, passed }) => ({ step, passed })),
      policy: { mode: result.policy.mode, maxAgeMs: result.policy.maxAgeMs },
    };
    try {
      const written = await CitationVerificationModel.updateOne(
        filter,
        { $set: set },
        // a row the verifier expected at a revision is never created anew
        { upsert: previousRevision === null, runValidators: true },
      );
      return written.matchedCount + written.upsertedCount === 1;
    } catch (error) {
      // the row is there, at another revision or newer: the upsert's insert collides with it
      if ((error as { code?: unknown }).code === DUPLICATE_KEY) return false;
      throw error;
    }
  }
}
