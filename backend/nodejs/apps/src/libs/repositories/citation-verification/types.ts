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

export interface CitationVerification {
  citationId: string;
  status: CitationVerificationStatus;
  /** When the check that set this row read its source; null while it never has. */
  lastVerifiedAt: Date | null;
  /** The source revision the result holds for; null when none is known. */
  verifiedRevision: string | null;
  checks: VerificationCheck[];
  policy: { mode: VerificationPolicyMode; maxAgeMs: number | null };
}

/** What a citation reads as before any check. */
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
  /**
   * Stores `result` only while the row is as the verifier read it: its `verifiedRevision` is `previousRevision` (null:
   * no row, or a row with no revision) and it was not set by a check that read its source after this one. False when a
   * newer result is stored: the slower check is dropped, never written over it.
   */
  recordVerification(
    orgId: string,
    result: CitationVerification,
    previousRevision: string | null,
  ): Promise<boolean>;
}
