/**
 * The document-store side of erasing a deleted organisation: which deleted organisations are due, the erase progress on
 * the organisation's own record (which stays as a tombstone), and the removal of every document that names it.
 */

/** `deleted`: an organisation an admin deleted. `selected`: an edition's own selection of organisations to erase. */
export type OrgEraseTrack = 'deleted' | 'selected';

/** A deleted organisation as the purge selects it. */
export interface DeletedOrg {
  id: string;
  deletedAt?: Date;
}

/** Where one erase of the organisation stands; each track keeps its own. */
export interface OrgEraseProgress {
  requestedAt?: Date;
  attempts?: number;
  zeroCheck?: OrgZeroCheck;
  erasedAt?: Date;
  /** Final checks that failed, and when the next request may go (`markChecked`). */
  residualChecks?: number;
  retryAt?: Date;
}

export interface OrgZeroCheck {
  at: Date;
  ok: boolean;
  /** Non-zero counts by store or kind. */
  residual: Record<string, number>;
}

/** Contact details the tombstone may drop once the organisation is erased. */
export type TombstoneField =
  'contactEmail' | 'phoneNumber' | 'permanentAddress';

export interface OrgEraseRepository {
  /**
   * Every organisation whose own record says deleted and is not erased yet, with or without a `deletedAt`; one that is only
   * being created, or has no record, is never listed. All of them or an error, never a part.
   */
  listDeleted(): Promise<string[]>;
  /** Stamps `deletedAt` (now) on up to `limit` deleted organisations without one; how many it stamped. */
  stampMissingDeletedAt(now: Date, limit: number): Promise<number>;
  /** Deleted organisations whose delete-time deactivation has not completed yet. */
  listUndeactivated(limit: number): Promise<DeletedOrg[]>;
  /** Records that the deactivation completed. */
  markDeactivated(orgId: string, at: Date): Promise<void>;
  /**
   * Deleted on or before `cutoff`, not erased by the `deleted` track, and not waiting out a failed final check (its
   * `retryAt` after `now`, the current time unless given); oldest delete first. Waiting ones are left out before `limit`, so they hold no slot.
   */
  listEraseDue(cutoff: Date, limit: number, now?: Date): Promise<DeletedOrg[]>;
  /** The track's progress (empty when it never started, or the organisation is unknown). */
  getProgress(orgId: string, track: OrgEraseTrack): Promise<OrgEraseProgress>;
  /** Asks again: stamps `requestedAt`, and counts an attempt when `retry`. */
  markRequested(
    orgId: string,
    track: OrgEraseTrack,
    at: Date,
    retry: boolean,
  ): Promise<void>;
  /**
   * Stores the final check. Passed: stamps `erasedAt` and drops `scrub` from the tombstone. Failed: clears `requestedAt`,
   * so the next step asks again; with `retryAt`, also counts a residual check and stores `retryAt`, before which it waits.
   */
  markChecked(
    orgId: string,
    track: OrgEraseTrack,
    check: OrgZeroCheck,
    scrub: readonly TombstoneField[],
    retryAt?: Date,
  ): Promise<void>;
  /** Removes every document of the organisation but its own record and those of the `retained` kinds; removed per kind. */
  deleteOrgDocs(
    orgId: string,
    retained: ReadonlySet<string>,
  ): Promise<Record<string, number>>;
  /** What `deleteOrgDocs` would remove, per kind (only kinds with documents). */
  countOrgDocs(
    orgId: string,
    retained: ReadonlySet<string>,
  ): Promise<Record<string, number>>;
  /** The email addresses of every account of the organisation, removed ones included. */
  listUserEmails(orgId: string): Promise<string[]>;
}
