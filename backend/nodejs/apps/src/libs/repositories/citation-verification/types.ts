/**
 * The verification row of one citation (design 3.12, 3.14): whether its source still says what it quotes. Its own
 * mutable row, set by the verifier only, never a field of the citation: an answer's citation stays as it was written, and
 * a memory's citation is part of the memory. A citation with no row is `unverified`; nothing is written when an answer is
 * saved or a record changes, so a record cited by many answers costs no write per answer.
 */
export const CITATION_VERIFICATION_STATUSES = [
  'unverified',
  'verified',
  'moved',
  'changed',
  'source_gone',
  'unreachable',
  'unverifiable',
] as const;
export type CitationVerificationStatus =
  (typeof CITATION_VERIFICATION_STATUSES)[number];

/** When a citation is checked again: by the source's kind (indexed, attachment and generated, chat, live and web). */
export const VERIFICATION_POLICY_MODES = [
  'on_event',
  'immutable',
  'authority',
  'ttl',
] as const;
export type VerificationPolicyMode = (typeof VERIFICATION_POLICY_MODES)[number];

/** The verifier's steps, cheapest first. */
export const VERIFICATION_STEPS = [
  'ready',
  'exists',
  'revision',
  'block_hash',
  'quote',
] as const;
export type VerificationStep = (typeof VERIFICATION_STEPS)[number];

export interface VerificationCheck {
  step: VerificationStep;
  passed: boolean;
}

export interface CitationVerificationResult {
  citationId: string;
  /** What the check found; `unreachable` (the read failed) is recorded as an attempt and changes nothing else. */
  status: Exclude<CitationVerificationStatus, 'unverified'>;
  /** The source revision the result holds for; null when none is known. */
  verifiedRevision: string | null;
  checks: VerificationCheck[];
  policy: { mode: VerificationPolicyMode; maxAgeMs: number | null };
}

/**
 * The row a check started from, as its caller read it before the check (`basisOf`): the verifier's answer carries it back
 * so the write lands only on that row. A row read when the answer arrives may already hold a newer check's result.
 * `lastVerifiedAt` is ISO 8601 (it crosses to and from the Python verifier as JSON).
 */
export interface VerificationBasis {
  version: number;
  status: CitationVerificationStatus;
  verifiedRevision: string | null;
  lastVerifiedAt: string | null;
}

/** A result as the Python verifier answers it: with the row it was checked against. */
export interface CheckedCitationResult extends CitationVerificationResult {
  basis: VerificationBasis;
}

export interface CitationVerification {
  citationId: string;
  /** The last real result (never `unreachable`), or `unverified` while there is none. */
  status: CitationVerificationStatus;
  /** When the store recorded that result (the store's clock); null while there is none. */
  lastVerifiedAt: Date | null;
  verifiedRevision: string | null;
  checks: VerificationCheck[];
  policy: { mode: VerificationPolicyMode; maxAgeMs: number | null };
  /** The latest check of any outcome, `unreachable` included (the store's clock); null while none ran. */
  lastAttemptAt: Date | null;
  lastAttemptStatus: CitationVerificationResult['status'] | null;
  /** The row's version, set by the store: 1 on the first write, one more on each; 0 when there is no row. */
  version: number;
}

/** What a citation reads as before any check: no row. */
export const unverified = (
  citationId: string,
  mode: VerificationPolicyMode,
): CitationVerification => ({
  citationId,
  status: 'unverified',
  lastVerifiedAt: null,
  verifiedRevision: null,
  checks: [],
  policy: { mode, maxAgeMs: null },
  lastAttemptAt: null,
  lastAttemptStatus: null,
  version: 0,
});

/** The basis of a check that starts from `row`. */
export const basisOf = (row: CitationVerification): VerificationBasis => ({
  version: row.version,
  status: row.status,
  verifiedRevision: row.verifiedRevision,
  lastVerifiedAt: row.lastVerifiedAt?.toISOString() ?? null,
});

export interface CitationVerificationReader {
  /** The stored rows of these citations of the org, by citation id; a citation without one is absent (`unverified`). */
  getVerifications(
    orgId: string,
    citationIds: readonly string[],
  ): Promise<Map<string, CitationVerification>>;
}

/**
 * The verifier's write. Only the verifier holds one (a test keeps every other module from importing it).
 */
export interface CitationVerificationWriter extends CitationVerificationReader {
  /** The org's rows in citation-id order after `page.after`, at most `page.limit` (the sweep's resumable page). */
  listVerifications(
    orgId: string,
    page: { after?: string; limit: number },
  ): Promise<CitationVerification[]>;
  /** Deletes the org's rows of these citations: rows whose citation is gone (the sweep's orphans). Counts them. */
  deleteVerifications(
    orgId: string,
    citationIds: readonly string[],
  ): Promise<number>;
  /**
   * Stores `result` only while the row is as the verifier read it (`read`: the row, or `unverified(...)` when there was
   * none): the same `version` and `verifiedRevision`. The version is the store's, so a check that read the row before
   * another write landed loses whatever clocks its host keeps. False when the row moved on: the slower check is dropped.
   * An `unreachable` result moves only the attempt fields.
   */
  recordVerification(
    orgId: string,
    result: CitationVerificationResult,
    read: Pick<CitationVerification, 'version' | 'verifiedRevision'>,
  ): Promise<boolean>;
}
