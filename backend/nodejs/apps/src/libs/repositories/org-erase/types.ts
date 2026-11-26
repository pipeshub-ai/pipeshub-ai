/**
 * The document-store side of erasing a deleted organisation: which deleted organisations are due, the erase progress on
 * the organisation's own record (which stays as a tombstone), and the removal of every document that names it.
 *
 * Only the MongoDB store has it for now; on PostgreSQL the org purge does not run (see `getOrgEraseRepository`).
 */

/** The organisation record as stored, so an erase state an edition keeps under another path can be read too. */
export type OrgEraseRow = Record<string, unknown> & {
  _id: string;
  deletedAt?: Date;
};

export interface OrgEraseRepository {
  /** Stamps `deletedAt` (now) on up to `limit` deleted organisations without one; how many it stamped. */
  stampMissingDeletedAt(now: Date, limit: number): Promise<number>;
  /** Deleted organisations whose delete-time deactivation has not completed yet. */
  listUndeactivated(limit: number): Promise<OrgEraseRow[]>;
  /** Deleted on or before `cutoff`, not erased yet, matching `filter` too; oldest delete first. */
  listEraseDue(
    cutoff: Date,
    filter: Record<string, unknown>,
    limit: number,
  ): Promise<OrgEraseRow[]>;
  /** The record whatever its state. */
  getOrg(orgId: string): Promise<OrgEraseRow | null>;
  /** Writes dotted paths of the record: `set`, then `unset`, then `inc`. */
  updateOrg(
    orgId: string,
    change: {
      set?: Record<string, unknown>;
      unset?: string[];
      inc?: Record<string, number>;
    },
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
