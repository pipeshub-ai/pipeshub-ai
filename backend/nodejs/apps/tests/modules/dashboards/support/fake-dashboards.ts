import type { DashboardDto, DashboardRepository } from '../../../../src/libs/repositories/dashboard';
import { readStored } from '../../../../src/modules/dashboards/contract/reader';
import { definition, tile } from '../../../stores/contract/dashboard.contract';

export const ORG = '64f0c0ffee0000000000000a';
export const ADA = '64f0c0ffee0000000000000b';
export const DASHBOARD = '64f0c0ffee0000000000000d';
/** Words a person wrote, or that name one: none may be in a line of the log. */
export const WORDS = { title: 'Secret plan of Ada', value: 'acquisition-target', tile: 'Who is behind it', query: 'the_secret_query', container: 'container-key-77', search: 'plan of' };

/** Tile t1 counts by a value, t2 inside a container. */
export const twoTiles = (title = WORDS.title): Record<string, unknown> => ({
  ...definition(title, [tile(WORDS.tile, 't1', WORDS.query), tile(WORDS.tile, 't2', 'keyed')]),
  queries: {
    [WORDS.query]: { where: [{ field: 'labels', in: [WORDS.value] }] },
    keyed: { where: [{ container: { ids: [WORDS.container] } }] },
  },
});

export const dashboard = (own: Partial<DashboardDto> = {}): DashboardDto => ({
  _id: DASHBOARD,
  orgId: ORG,
  ownerUserId: ADA,
  version: 3,
  shareRevision: 0,
  definition: readStored(twoTiles()),
  shares: [],
  savedBy: ADA,
  savedAt: new Date('2026-05-01T10:00:00.000Z'),
  createdAt: new Date('2026-04-01T10:00:00.000Z'),
  ...own,
});

/** One dashboard, Ada's; every other question has the answer of one that is not there. */
export const oneDashboard = (d: DashboardDto = dashboard()): DashboardRepository => {
  const theirs = (who: { orgId: string; userId: string }, id: string): boolean => who.orgId === d.orgId && who.userId === d.ownerUserId && id === d._id;
  return {
    list: async () => ({ rows: [{ _id: d._id, title: WORDS.title, version: d.version, readers: 0, savedAt: d.savedAt, createdAt: d.createdAt }], total: 1 }),
    findOpenable: async (who: never, id: string) => (theirs(who, id) ? d : null),
    create: async () => d,
    saveVersion: async (who: never, id: string, expected: { version: number }) => (theirs(who, id) ? (expected.version === d.version ? { ...d, version: d.version + 1 } : 'conflict') : null),
    remove: async (who: never, id: string) => theirs(who, id),
  } as unknown as DashboardRepository;
};

/** The header that signs in as somebody (`authenticateAsSaid`). */
export const as = (user: Record<string, unknown> = {}): Record<string, string> => ({
  'x-as': JSON.stringify({ orgId: ORG, userId: ADA, tokenClass: 'session', ...user }),
});
