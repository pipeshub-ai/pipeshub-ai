/**
 * Whether an organisation is still live, for the session checks every authenticated request makes (the HTTP
 * middleware, the desktop socket, and the other services, which ask Node about each session). A deleted
 * organisation's sessions end at once, not when their tokens expire. The answer is kept per process for a short
 * while so a busy organisation costs one read per window; a delete in this process forgets it at once, and other
 * processes see it within the window.
 */
export const ORG_DELETED_MESSAGE = 'This organization has been deleted';

/** How long an answer is reused, in ms. */
export const ORG_LIVENESS_TTL_MS = 30_000;
const MAX_ENTRIES = 10_000;

export type OrgLivenessReader = (orgId: string) => Promise<boolean>;

// Loaded on first use: the session checks load early, and the repositories pull in the whole store layer.
const defaultReader: OrgLivenessReader = async (orgId) => {
  const { getOrgRepository } = await import('../repositories/org');
  return getOrgRepository().isActive(orgId);
};

let reader: OrgLivenessReader = defaultReader;
const answers = new Map<string, { live: boolean; until: number }>();

/** Reads under the caller's organisation context (the repository checks it); a failed read throws. */
export async function isOrgLive(
  orgId: string,
  now: number = Date.now(),
): Promise<boolean> {
  const kept = answers.get(orgId);
  if (kept && kept.until > now) return kept.live;
  const live = await reader(orgId);
  answers.delete(orgId);
  if (answers.size >= MAX_ENTRIES) {
    const oldest = answers.keys().next().value;
    if (oldest !== undefined) answers.delete(oldest);
  }
  answers.set(orgId, { live, until: now + ORG_LIVENESS_TTL_MS });
  return live;
}

/** Called when an organisation is deleted (or restored) in this process; no argument forgets every answer. */
export function forgetOrgLiveness(orgId?: string): void {
  if (orgId === undefined) answers.clear();
  else answers.delete(orgId);
}

/** Replaces how liveness is read (tests); no argument restores the repository read. Forgets every answer. */
export function setOrgLivenessReader(next?: OrgLivenessReader): void {
  reader = next ?? defaultReader;
  answers.clear();
}
