/**
 * Where the citation checks park the records whose `recordIndexed` check kept failing (MEM-V2-CIT-3b), per org:
 * `<prefix><orgId>/<recordId>/<attemptedAt>.<parkedAt>.<nonce>`. The org erase removes an org's directory.
 */
export const CITATION_PARKED_PREFIX = '/services/citationVerify/parked/';

/** Where the citation backfill (MEM-V2-CIT-5) marks an org done: `<prefix><orgId>`, the time it finished. */
export const CITATION_BACKFILL_DONE_PREFIX = '/services/citationBackfill/done/';
