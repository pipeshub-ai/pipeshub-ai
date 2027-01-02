import sinon from 'sinon';
import { getUserRepository } from '../../../../src/libs/repositories/user';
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
  sharingStopped: null,
  ownedSince: null,
  savedBy: ADA,
  savedAt: new Date('2026-05-01T10:00:00.000Z'),
  createdAt: new Date('2026-04-01T10:00:00.000Z'),
  ...own,
});

/** One dashboard, Ada's; every other question has the answer of one that is not there. */
export const oneDashboard = (d: DashboardDto = dashboard()): DashboardRepository => {
  const theirs = (who: { orgId: string; userId: string }, id: string): boolean => who.orgId === d.orgId && who.userId === d.ownerUserId && id === d._id;
  return {
    list: async () => ({ rows: [{ _id: d._id, ownerUserId: d.ownerUserId, title: WORDS.title, version: d.version, readers: 0, savedAt: d.savedAt, createdAt: d.createdAt }], total: 1 }),
    findOpenable: async (who: never, id: string) => (theirs(who, id) ? { relation: 'owner', dashboard: d } : null),
    create: async () => d,
    saveVersion: async (who: never, id: string, expected: { version: number }) => (theirs(who, id) ? (expected.version === d.version ? { ...d, version: d.version + 1 } : 'conflict') : null),
    history: async (who: never, id: string) => (theirs(who, id) ? [{ version: d.version, title: WORDS.title, savedBy: ADA, savedAt: d.savedAt }] : []),
    findVersion: async (who: never, id: string, version: number) => (theirs(who, id) && version > 0 && version <= d.version ? { definition: d.definition } : null),
    remove: async (who: never, id: string) => theirs(who, id),
    setShares: async (who: never, id: string) => (theirs(who, id) ? d : null),
    unshareAll: async () => null,
    listShared: async () => ({ rows: [], total: 0 }),
  } as unknown as DashboardRepository;
};

/** The accounts, without a store: whoever asks is a live person of this role, and so is everybody they name. */
export const stubPeople = (role: 'member' | 'admin' = 'member'): void => {
  const users = getUserRepository();
  sinon.stub(users, 'getAuthSnapshot').resolves({ role } as never);
  sinon.stub(users, 'getRoleSnapshot').resolves({ role } as never);
  sinon.stub(users, 'holdLivePeople').callsFake(async (_org, ids) => ids);
  sinon.stub(users, 'listNamesByIds').resolves([]);
};

/** The header that signs in as somebody (`authenticateAsSaid`). */
export const as = (user: Record<string, unknown> = {}): Record<string, string> => ({
  'x-as': JSON.stringify({ orgId: ORG, userId: ADA, tokenClass: 'session', ...user }),
});
