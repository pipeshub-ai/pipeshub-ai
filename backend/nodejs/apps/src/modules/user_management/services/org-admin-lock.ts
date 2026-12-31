import {
  ConflictError,
  ServiceUnavailableError,
} from '../../../libs/errors/http.errors';
import {
  createUnitOfWork,
  unitsAreAtomic,
} from '../../../libs/repositories/doc-store';
import { getUserRepository } from '../../../libs/repositories/user';
import { Logger } from '../../../libs/services/logger.service';

/** How long a change waits for the ones ahead of it. */
export const orgAdminLockTiming = { waitMs: 10_000, retryMs: 25 };

export const ORG_ADMIN_LOCK_BUSY_MESSAGE =
  'Another change that affects who can sign in is still being saved, so nothing was changed. Try again in a moment.';

export interface HeldAdminLock {
  /**
   * Right before the write: false when the lock can no longer be relied on, so nothing may be written. It asks the
   * store, but cannot speak for the time between its answer and the end of the write: a lock the store ends there
   * goes unnoticed.
   */
  confirm(): Promise<boolean>;
}

const busy = (): ServiceUnavailableError =>
  new ServiceUnavailableError(ORG_ADMIN_LOCK_BUSY_MESSAGE);

/**
 * Runs `body` while no other change to these organizations' administrators or to how they sign in can run, in this or
 * in any other server process. The organizations are locked in ascending id order, so two callers never wait for each
 * other in a circle.
 *
 * `body` reads what it judges from the stores (never a cache), and runs at most once. The lock holds only itself: what
 * `body` writes is not part of its transaction, and stays when the lock's own commit fails.
 */
export async function underOrgAdminLock<T>(
  orgIds: readonly string[],
  rsAvailable: boolean,
  body: (held: HeldAdminLock) => Promise<T>,
): Promise<T> {
  const ids = [...new Set(orgIds)].sort();
  if (ids.length === 0)
    throw new Error('underOrgAdminLock needs an organization');
  const users = getUserRepository();

  if (!unitsAreAtomic(rsAvailable)) {
    const lease = (
      next: number,
      confirms: Array<() => Promise<boolean>>,
    ): Promise<T> => {
      const id = ids[next];
      return id === undefined
        ? body({
            confirm: async () =>
              (await Promise.all(confirms.map((c) => c()))).every(Boolean),
          })
        : users.withAdminLease(id, (held) =>
            lease(next + 1, [...confirms, () => held.confirm()]),
          );
    };
    // A lease another change holds answers with the lease's own 503.
    return lease(0, []);
  }

  let done: { value: T } | { error: unknown } | undefined;
  const deadline = Date.now() + orgAdminLockTiming.waitMs;
  let attempts = 0;
  try {
    await createUnitOfWork(true).run(async (tx) => {
      // The store runs this again after a write conflict; once `body` has run there is nothing left to do.
      if (done) return;
      if (attempts++ > 0) {
        if (Date.now() > deadline) throw busy();
        await new Promise((r) => setTimeout(r, orgAdminLockTiming.retryMs));
      }
      await users.lockOrgsAdminChanges(ids, tx);
      const [first = ''] = ids;
      // One at a time: a unit of MongoDB takes no two operations at once, and a holder both renews and asks.
      let asked: Promise<boolean> = Promise.resolve(true);
      const confirm = (): Promise<boolean> =>
        (asked = asked.then(() =>
          users.assertOrgAdminChangesLocked(first, tx).then(
            () => true,
            (error: unknown) => {
              Logger.getInstance().warn(
                'The organization admin lock was lost',
                {
                  error: error instanceof Error ? error.name : 'unknown',
                },
              );
              return false;
            },
          ),
        ));
      try {
        done = { value: await body({ confirm }) };
      } catch (error) {
        done = { error };
      }
      // A question still under way must not meet the commit.
      await asked;
    });
  } catch (error) {
    // PostgreSQL gave up waiting for the row.
    if (!done) throw error instanceof ConflictError ? busy() : error;
    Logger.getInstance().warn(
      'The organization admin lock was not committed cleanly; the change it guarded stands',
      { error: error instanceof Error ? error.name : 'unknown' },
    );
  }
  if (!done) throw busy();
  if ('error' in done) throw done.error;
  return done.value;
}
