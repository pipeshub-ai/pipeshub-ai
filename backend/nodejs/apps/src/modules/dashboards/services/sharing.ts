import {
  getDashboardRepository,
  type DashboardDto,
  type DashboardPerson,
  type ExpectedState,
} from '../../../libs/repositories/dashboard';
import {
  createUnitOfWork,
  unitsAreAtomic,
} from '../../../libs/repositories/doc-store';
import { getUserRepository } from '../../../libs/repositories/user';

/** Tries to take somebody off again who left while the dashboard was shared with them; every try reads it anew. */
const TAKE_BACK_TRIES = 5;

/**
 * Shares a dashboard with more people. They are held as live members until the share is written, so that a removal of one of
 * them comes before it, and it is refused, or after it, and the erase finds it. A standalone MongoDB cannot hold anybody:
 * there it is looked at again after the write, and when one is gone everybody this added is taken off again. `added`: who did
 * not read it before.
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
  const shared = await createUnitOfWork(rsAvailable).run(async (tx) => {
    const held = await users.holdLivePeople(owner.orgId, asked, tx);
    if (held.length < asked.length) return 'not-members' as const;
    return getDashboardRepository().setShares(
      owner,
      id,
      expected,
      { add: asked.map((p) => ({ type: 'user', id: p })) },
      tx,
    );
  });
  if (shared === null || typeof shared === 'string') return shared;
  const added = shared.shares
    .map((s) => s.principal.id)
    .filter((p) => !before.has(p));
  if (unitsAreAtomic(rsAvailable)) return { dashboard: shared, added };
  const still = await users.holdLivePeople(owner.orgId, asked);
  const gone = asked.filter((p) => !still.includes(p));
  if (gone.length === 0) return { dashboard: shared, added };
  // Whoever left goes in any case; the others because all of them are added or none.
  await takeOff(owner, id, shared, [...new Set([...gone, ...added])]);
  return 'not-members';
}

async function takeOff(
  owner: DashboardPerson,
  id: string,
  shared: DashboardDto,
  people: string[],
): Promise<void> {
  const dashboards = getDashboardRepository();
  const remove = people.map((p) => ({ type: 'user' as const, id: p }));
  let state: ExpectedState = shared;
  for (let left = TAKE_BACK_TRIES; left > 0; left -= 1) {
    if (
      (await dashboards.setShares(owner, id, state, { remove })) !== 'conflict'
    )
      return;
    const now = await dashboards.findOpenable(owner, id);
    // It is gone, or somebody else took it over in this moment with its readers: on a server without transactions that stays open.
    if (now?.relation !== 'owner') return;
    state = now.dashboard;
  }
  throw new Error('a person who has left could not be taken off a dashboard');
}
