/**
 * Where the citation checks park the records whose `recordIndexed` check kept failing (MEM-V2-CIT-3b), per org:
 * `<prefix><orgId>/<recordId>/<attemptedAt>.<parkedAt>.<nonce>`. The org erase removes an org's directory.
 */
export const CITATION_PARKED_PREFIX = '/services/citationVerify/parked/';
