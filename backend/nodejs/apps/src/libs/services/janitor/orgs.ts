import { getIdentityPort } from '../../repositories/identity';
import type { JanitorBatchResult, JanitorContext } from './types';

/** What one page of one organisation did; `next` is where its next page starts, null once it has no more. */
export type OrgPage = Omit<
  JanitorBatchResult,
  'more' | 'cursor' | 'backlog'
> & { next: string | null };

export interface ForEachOrgOptions {
  /** Removed organisations too: what a cross-org retention trims must not outlive its organisation's delete. */
  includeDeleted: boolean;
  /**
   * After the organisations: a pass for each id the task's own rows name that no organisation record holds (rows left
   * by an organisation removed outright). Returns the first such id after `after` (null: from the start), or null.
   */
  vanished?: (after: string | null) => Promise<string | null>;
  /** Ends the walk with a pass for rows that name no organisation (`orgId` null). */
  unowned?: boolean;
}

/** Where a walk is: an organisation, an id no organisation holds, or the unowned pass (`org: null`). */
type Stop = { org: string | null } | { vanished: string };

/**
 * One batch of a task that works organisation by organisation, in id order, on every document store: runs `page` for
 * the organisation the cursor names (the first one on a fresh cursor) and moves to the next organisation once that one
 * reports no more. The organisations come first, then the vanished ones, then the unowned pass. The cursor is
 * `{ org, after }` (`org: null` is the unowned pass) or `{ vanished, after }`.
 */
export async function forEachOrg(
  ctx: JanitorContext,
  opts: ForEachOrgOptions,
  page: (
    orgId: string | null,
    after: string | undefined,
    where: { vanished: boolean },
  ) => Promise<OrgPage>,
): Promise<JanitorBatchResult> {
  const identity = getIdentityPort();
  const afterOrgs = async (from: string | null): Promise<Stop | undefined> => {
    const v = opts.vanished ? await opts.vanished(from) : null;
    if (v !== null) return { vanished: v };
    return opts.unowned ? { org: null } : undefined;
  };
  const firstOrg = async (): Promise<Stop | undefined> => {
    const org = await identity.nextOrgId(null, opts.includeDeleted);
    return org !== null ? { org } : afterOrgs(null);
  };
  const following = async (stop: Stop): Promise<Stop | undefined> => {
    if ('vanished' in stop) return afterOrgs(stop.vanished);
    if (stop.org === null) return undefined;
    const org = await identity.nextOrgId(stop.org, opts.includeDeleted);
    return org !== null ? { org } : afterOrgs(null);
  };

  const { org: storedOrg, vanished: storedVanished } = ctx.cursor;
  let stop: Stop | undefined;
  let resumed = true;
  if (typeof storedVanished === 'string' && opts.vanished)
    stop = { vanished: storedVanished };
  else if (typeof storedOrg === 'string' || storedOrg === null)
    stop = { org: storedOrg };
  else {
    // a cursor without an organisation (an older release's) starts over
    resumed = false;
    stop = await firstOrg();
  }
  if (stop === undefined)
    return {
      processed: 0,
      deleted: 0,
      skipped: 0,
      failed: 0,
      more: false,
      cursor: {},
    };
  const after =
    resumed && typeof ctx.cursor.after === 'string'
      ? ctx.cursor.after
      : undefined;
  const isVanished = 'vanished' in stop;
  const orgId = 'vanished' in stop ? stop.vanished : stop.org;
  const { next, ...counts } = await page(orgId, after, {
    vanished: isVanished,
  });
  if (next !== null)
    return { ...counts, more: true, cursor: { ...stop, after: next } };
  const then = await following(stop);
  return then === undefined
    ? { ...counts, more: false, cursor: {} }
    : { ...counts, more: true, cursor: { ...then } };
}
