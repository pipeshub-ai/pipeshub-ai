import {
  basisOf,
  getCitationVerificationWriter,
  unverified,
  type CheckedCitationResult,
  type CitationVerification,
  type CitationVerificationWriter,
  type VerificationBasis,
} from '../../../libs/repositories/citation-verification';
import { Logger } from '../../../libs/services/logger.service';
import { classifyError } from '../../../libs/utils/error-class';

const logger = Logger.getInstance({ service: 'Citation Verifier' });

/** How many times a decisive result is written again after another check moved only the row's attempt fields. */
export const MAX_WRITE_ATTEMPTS = 4;

export interface RecordedResults {
  written: number;
  /** Lost to a result another check recorded first, or not worth recording (`unreachable` that lost). */
  dropped: number;
  /** The store failed on them; the others were still written. */
  failed: number;
}

/**
 * Which recorded result a row holds. `lastVerifiedAt` is the store's time of that result and only a result moves it (a
 * failed read does not), so a re-check that recorded the same status and revision still reads as another result.
 */
const decided = (row: VerificationBasis): string =>
  JSON.stringify([
    row.status,
    row.verifiedRevision,
    row.lastVerifiedAt === null ? null : Date.parse(row.lastVerifiedAt),
  ]);

/**
 * Records the verifier's results (MEM-V2-CIT-3; the checks run in the Python verifier, which has the graph and the
 * blocks). Each write lands only on the row the check started from (`basis`), never on one read when the answer
 * arrives: a newer check's result may have landed in between. When it loses, the row is read again: if another check
 * moved only the attempt fields (an `unreachable`, which bumps the version), the decisive result is written again on the
 * new version; if another check recorded a result of its own, that result stands and this one is dropped.
 */
export async function recordVerificationResults(
  orgId: string,
  results: readonly CheckedCitationResult[],
  writer: CitationVerificationWriter = getCitationVerificationWriter(),
): Promise<RecordedResults> {
  const record = async (result: CheckedCitationResult): Promise<boolean> => {
    const { basis, ...checked } = result;
    let read: Pick<CitationVerification, 'version' | 'verifiedRevision'> =
      basis;
    for (let attempt = 1; ; attempt += 1) {
      if (await writer.recordVerification(orgId, checked, read)) return true;
      if (result.status === 'unreachable' || attempt === MAX_WRITE_ATTEMPTS)
        return false;
      const now =
        (await writer.getVerifications(orgId, [result.citationId])).get(
          result.citationId,
        ) ?? unverified(result.citationId, result.policy.mode);
      if (decided(basisOf(now)) !== decided(basis)) return false;
      read = now;
    }
  };
  let written = 0;
  let failed = 0;
  for (const result of results) {
    try {
      if (await record(result)) written += 1;
    } catch (error) {
      // One row the store would not take must not cost the others theirs; this is where the failure is handled.
      failed += 1;
      logger.warn('citation_verify.write_failed', {
        org_id: orgId,
        citation_id: result.citationId,
        error_class: classifyError(error),
      });
    }
  }
  return { written, dropped: results.length - written - failed, failed };
}
