import {
  getDashboardRepository,
  type DashboardPerson,
  type DashboardViewer,
  type MadeDashboard,
  type NewDashboard,
} from '../../../libs/repositories/dashboard';
import {
  createUnitOfWork,
  unitsAreAtomic,
} from '../../../libs/repositories/doc-store';
import { audit } from '../../../libs/services/audit';
import type { DefinitionData, StoredQuery } from '../contract/reader';
import { principalsOf } from '../principals';

type Json = Record<string, unknown>;

/**
 * The definition as a new dashboard of somebody else holds it. The names the author gave the queries stay behind: they are told
 * to no reader, and so the owner is never asked about them. Tiles get ids of their own when it is made.
 */
export function definitionToCopy({
  tiles,
  queries,
  ...rest
}: DefinitionData): Json {
  const names = new Map<string, string>();
  const nameOf = (query: string): string => {
    const known = names.get(query) ?? `q${String(names.size + 1)}`;
    names.set(query, known);
    return known;
  };
  const copied = tiles.map(({ id: _given, query, ...tile }) => ({
    ...tile,
    ...(query !== undefined && { query: nameOf(query) }),
  }));
  // The contract lets no query stand that no tile asks for.
  const asked = [...names].map(([was, name]): [string, StoredQuery] => [
    name,
    queries[was] as StoredQuery,
  ]);
  return { ...rest, queries: Object.fromEntries(asked), tiles: copied };
}

/**
 * Makes a copy that rests on the right to open what it was made of. That can have ended since the copy was asked for: the query
 * service is asked in between. So the right, and the version whose words the person was shown, are held until the copy is
 * written: whatever ends either comes before it, and there is no copy, or after it. A standalone MongoDB holds nothing. There
 * the copy is written so that nothing shows it, the right is looked at again, and only then is the copy opened. Null: not theirs
 * to open.
 */
export async function makeCopy(
  copier: DashboardPerson,
  from: { id: string; version: number },
  copy: Omit<NewDashboard, 'owner'>,
  rsAvailable: boolean,
): Promise<MadeDashboard | 'key-reused' | 'too-many' | 'conflict' | null> {
  const dashboards = getDashboardRepository();
  const asViewer = async (): Promise<DashboardViewer> => ({
    ...copier,
    principals: await principalsOf(copier),
  });
  const viewer = await asViewer();
  const atomic = unitsAreAtomic(rsAvailable);
  const made = await createUnitOfWork(rsAvailable).run(async (tx) => {
    const version = await dashboards.holdOpenable(viewer, from.id, tx);
    if (version === null) return null;
    if (version !== from.version) return 'conflict' as const;
    return dashboards.create(
      { ...copy, owner: copier, ...(!atomic && { pending: true }) },
      tx,
    );
  });
  if (made === null || typeof made === 'string' || !made.pending) return made;
  const still = await dashboards.findOpenable(await asViewer(), from.id);
  const notGiven = (reason: string): void =>
    audit('dashboard.create', { target: made._id, outcome: 'failure', reason });
  if (still === null) {
    notGiven('access_ended');
    // Nobody sees it, and it goes by itself: a delete that fails changes nothing of the answer.
    await dashboards.settle(copier, made._id, false).catch(() => null);
    return null;
  }
  const settled = await dashboards
    .settle(copier, made._id, true)
    .catch((error: unknown) => {
      // It can be open all the same, when only the answer was lost: whoever looks for copies finds its id.
      notGiven('not_confirmed');
      throw error;
    });
  if (settled === null) return null;
  const { pending: _pending, repeated: _repeated, ...copied } = made;
  // The one that opens it made it, also when an earlier try had written it.
  return { ...copied, ...(settled === 'was-open' && { repeated: true }) };
}
