import { beforeEach, describe, expect, it, vi } from 'vitest';

const api = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock('@/lib/api', () => ({ apiClient: api }));
vi.mock('@/config', () => ({ useAuthStore: { getState: () => ({ user: null }) } }));
vi.mock('@/lib/store/user-store', () => ({ useUserStore: { getState: () => ({ profile: { userId: 'viewer' } }) } }));

import { createKBShareAdapter } from '../share-adapter';
import { fetchShareUsersPaginated } from '@/app/components/share/utils';

const PERMISSIONS = [
  { id: 'k-creator', userId: 'creator', type: 'USER', name: 'Cora Creator', role: 'OWNER' },
  { id: 'k-viewer', userId: 'viewer', type: 'USER', name: 'Vic Viewer', role: 'OWNER' },
  { id: 'k-other', userId: 'other', type: 'USER', name: 'Otto Other', role: 'OWNER' },
  { id: 'k-writer', userId: 'writer', type: 'USER', name: 'Wes Writer', role: 'WRITER' },
  { id: 'creator', type: 'TEAM', name: 'A team whose id matches', role: 'READER' },
];

const answer = (kb: Promise<unknown>) =>
  api.get.mockImplementation((url: string) =>
    url.endsWith('/permissions') ? Promise.resolve({ data: { permissions: PERMISSIONS } }) : kb,
  );

const locked = async () =>
  Object.fromEntries((await createKBShareAdapter('kb1').getSharedMembers()).map((m) => [m.name, !!m.isLocked]));

beforeEach(() => vi.clearAllMocks());

describe('KB share adapter: locked rows', () => {
  it('locks the creator, and another owner for a viewer who is not the creator', async () => {
    answer(Promise.resolve({ data: { id: 'kb1', createdBy: 'creator' } }));
    expect(await locked()).toEqual({
      'Cora Creator': true,
      'Vic Viewer': false,
      'Otto Other': true,
      'Wes Writer': false,
      'A team whose id matches': false,
    });
    expect(api.get).toHaveBeenCalledWith('/api/v1/knowledgeBase/kb1', { suppressErrorToast: true });
  });

  it('locks the creator of a migrated collection, whose createdBy is the graph key', async () => {
    answer(Promise.resolve({ data: { id: 'kb1', createdBy: 'k-creator' } }));
    expect(await locked()).toEqual({
      'Cora Creator': true,
      'Vic Viewer': false,
      'Otto Other': true,
      'Wes Writer': false,
      'A team whose id matches': false,
    });
    const members = await createKBShareAdapter('kb1').getSharedMembers();
    // Changes still name the creator by user id.
    expect(members.find((m) => m.name === 'Cora Creator')?.id).toBe('creator');
  });

  it('still lists members, with no row locked, when the collection read fails', async () => {
    answer(Promise.reject(new Error('down')));
    expect(await locked()).toEqual({
      'Cora Creator': false,
      'Vic Viewer': false,
      'Otto Other': false,
      'Wes Writer': false,
      'A team whose id matches': false,
    });
  });

  it.each(['viewer', 'k-viewer'])('leaves other owners open for the creator, who may change them (createdBy %s)', async (createdBy) => {
    answer(Promise.resolve({ data: { id: 'kb1', createdBy } }));
    expect(await locked()).toMatchObject({ 'Vic Viewer': true, 'Otto Other': false, 'Cora Creator': false });
  });
});

it('KB share adapter: says who in a team can edit the collection, and that the others can view it', () => {
  expect(createKBShareAdapter('kb1').teamNotice).toMatch(/own or can edit the team can edit.*Other team members can view/);
});

describe('KB share adapter: service accounts', () => {
  const EMAIL = 'svc-nightly-org1@service.pipeshub.internal';

  it('asks for service accounts in the suggestions and marks them', async () => {
    api.get.mockResolvedValue({
      data: {
        users: [
          { id: 'u1', userId: 'u1', name: 'Ann', email: 'ann@example.com' },
          { id: 'u2', userId: 'u2', name: 'Nightly sync', email: EMAIL, kind: 'service' },
        ],
        pagination: { totalCount: 2 },
      },
    });
    const { users } = await createKBShareAdapter('kb1').getSharingUsersPaginated!({ page: 1, limit: 25 });
    expect(api.get.mock.calls[0][1].params.includeServiceAccounts).toBe('true');
    expect(users.map((u) => [u.name, u.isServiceAccount])).toEqual([
      ['Ann', false],
      ['Nightly sync', true],
    ]);
  });

  it('marks one that already has access, and nobody else', async () => {
    api.get.mockImplementation((url: string) =>
      Promise.resolve({
        data: url.endsWith('/permissions')
          ? {
              permissions: [
                { id: 'k1', userId: 'u1', type: 'USER', name: 'Ann', email: 'ann@example.com', role: 'READER' },
                { id: 'k2', userId: 'u2', type: 'USER', name: 'Nightly sync', email: EMAIL, role: 'READER' },
                { id: 't1', type: 'TEAM', name: 'Everyone', email: null, role: null },
              ],
            }
          : {},
      }),
    );
    const members = await createKBShareAdapter('kb1').getSharedMembers();
    expect(members.map((m) => m.isServiceAccount)).toEqual([false, true, false]);
  });
});

it('other share windows keep listing people only', async () => {
  api.get.mockResolvedValue({ data: { users: [] } });
  await fetchShareUsersPaginated({ page: 1, limit: 25 });
  expect(api.get.mock.calls[0][1].params.includeServiceAccounts).toBeUndefined();
});
