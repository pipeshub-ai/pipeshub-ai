// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import { randomUUID } from 'crypto';
import {
  getDashboardRepository,
  type DashboardDto,
  type DashboardPerson,
  type ExpectedState,
} from '../../../../libs/repositories/dashboard';
import {
  createUnitOfWork,
  unitsAreAtomic,
} from '../../../../libs/repositories/doc-store';
import { getUserRepository } from '../../../../libs/repositories/user';
import { Logger } from '../../../../libs/services/logger.service';

const logger = Logger.getInstance({ service: 'Dashboards' });

/**
 * Shares a dashboard with more people. They are held as live members until the share is written, so that a removal of one of
 * them comes before it, and it is refused, or after it, and the erase finds it. A standalone MongoDB cannot hold anybody:
 * there it is looked at again after the write, and when one is gone, or that look fails, everybody this added is taken off
 * again. `added`: who did not read it before.
 */
export async function shareWith(
  owner: DashboardPerson,
  id: string,
  expected: ExpectedState,
  people: readonly string[],
  rsAvailable: boolean,
): Promise<
  | { dashboard: DashboardDto; added: string[] }
  | 'conflict'
  | 'too-many'
  | 'not-members'
  | 'newer-version'
  | null
> {
  // Before anybody is looked up: for a dashboard that is not theirs, the answer says nothing about the people named.
  const own = await getDashboardRepository().findOpenable(owner, id);
  if (own?.relation !== 'owner') return null;
  // Its words could not be shown to whoever shares it. A version saved after this look is refused by `expected`.
  if (own.dashboard.definition === null) return 'newer-version';
  // So the readers seen here are the ones the share is added to.
  if (own.dashboard.shareRevision !== expected.shareRevision) return 'conflict';
  const before = new Set(own.dashboard.shares.map((s) => s.principal.id));
  const users = getUserRepository();
  const asked = [...new Set(people.map((p) => p.toLowerCase()))];
  const shareId = randomUUID();
  // Whoever owns it by now: it can have passed on in this moment, and its new owner was not asked about these readers.
  const takeBack = async (gone: readonly string[]): Promise<void> => {
    try {
      await getDashboardRepository().takeBackShare(owner.orgId, id, {
        shareId,
        gone,
      });
    } catch (error) {
      logger.error('dashboard.share_not_taken_back', { dashboard_id: id });
      throw error;
    }
  };
  // Who shares it is told that it failed, so nobody may have it from this.
  const failed = async (error: unknown): Promise<never> => {
    await takeBack([]).catch(() => undefined);
    throw error;
  };
  const shared = await createUnitOfWork(rsAvailable)
    .run(async (tx) => {
      const held = await users.holdLivePeople(owner.orgId, asked, tx);
      if (held.length < asked.length) return 'not-members' as const;
      return getDashboardRepository().setShares(
        owner,
        id,
        expected,
        { add: asked.map((p) => ({ type: 'user', id: p })), shareId },
        tx,
      );
    })
    // It can be written all the same: a connection that ends takes the answer with it.
    .catch(failed);
  if (shared === null || typeof shared === 'string') return shared;
  const added = shared.shares
    .map((s) => s.principal.id)
    .filter((p) => !before.has(p));
  if (unitsAreAtomic(rsAvailable)) return { dashboard: shared, added };
  const still = await users.holdLivePeople(owner.orgId, asked).catch(failed);
  const gone = asked.filter((p) => !still.includes(p));
  if (gone.length === 0) return { dashboard: shared, added };
  // Whoever left goes in any case; the others because all of them are added or none.
  await takeBack(gone);
  return 'not-members';
}
