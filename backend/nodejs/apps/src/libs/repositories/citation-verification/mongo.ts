import type { UpdateQuery } from 'mongoose';
import {
  CitationVerificationModel,
  type ICitationVerification,
} from '../../../modules/enterprise_search/schema/citation.verification.schema';
import type {
  CitationVerification,
  CitationVerificationResult,
  CitationVerificationWriter,
} from './types';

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
  lastAttemptAt: doc.lastAttemptAt ?? null,
  lastAttemptStatus: (doc.lastAttemptStatus ??
    null) as CitationVerification['lastAttemptStatus'],
  version: doc.version,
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
    result: CitationVerificationResult,
    read: Pick<CitationVerification, 'version' | 'verifiedRevision'>,
  ): Promise<boolean> {
    const first = read.version === 0;
    const failed = result.status === 'unreachable';
    const attempt = { lastAttemptStatus: result.status };
    const outcome = {
      status: result.status,
      verifiedRevision: result.verifiedRevision,
      checks: result.checks.map(({ step, passed }) => ({ step, passed })),
      policy: { mode: result.policy.mode, maxAgeMs: result.policy.maxAgeMs },
    };
    // Times are the store's clock ($currentDate), the order is the row's version: no verifier host clock decides.
    const update: UpdateQuery<ICitationVerification> = first
      ? {
          $set: {
            orgId,
            citationId: result.citationId,
            version: 1,
            ...attempt,
            ...(failed
              ? {
                  status: 'unverified',
                  verifiedRevision: null,
                  checks: [],
                  policy: outcome.policy,
                  lastVerifiedAt: null,
                }
              : outcome),
          },
          $currentDate: failed
            ? { lastAttemptAt: true }
            : { lastAttemptAt: true, lastVerifiedAt: true },
        }
      : {
          $set: failed ? attempt : { ...outcome, ...attempt },
          $inc: { version: 1 },
          $currentDate: failed
            ? { lastAttemptAt: true }
            : { lastAttemptAt: true, lastVerifiedAt: true },
        };
    try {
      const written = await CitationVerificationModel.updateOne(
        first
          ? {
              _id: rowId(orgId, result.citationId),
              orgId,
              version: { $exists: false },
            }
          : {
              _id: rowId(orgId, result.citationId),
              orgId,
              version: read.version,
              verifiedRevision: read.verifiedRevision,
            },
        update,
        // only a first check creates the row; one that read a row never resurrects it
        { upsert: first, runValidators: true },
      );
      return written.matchedCount + written.upsertedCount === 1;
    } catch (error) {
      // the row is there already: the first check's insert collides with it
      if ((error as { code?: unknown }).code === DUPLICATE_KEY) return false;
      throw error;
    }
  }
}
