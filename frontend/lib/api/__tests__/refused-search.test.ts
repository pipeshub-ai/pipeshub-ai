/** The people, groups and teams lists: a search the server's markup check refuses finds nobody, and is not an error. */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { installMemoryStorage, jwtExpiringIn } from './sse-response';

installMemoryStorage();

vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return { useAuthStore: auth.useAuthStore, logoutAndRedirect: vi.fn() };
});

const { useAuthStore } = await import('@/lib/store/auth-store');
const { fakeApi } = await import('./fake-api');
const { useToastStore } = await import('@/lib/store/toast-store');
const { UsersApi } = await import('@/app/(main)/workspace/users/api');
const { GroupsApi } = await import('@/app/(main)/workspace/groups/api');
const { TeamsApi } = await import('@/app/(main)/workspace/teams/api');

const toasts = () => useToastStore.getState().toasts.filter((t) => !t.isExiting);
const refusal = (status: number) => ({
  status,
  data: { error: { code: 'HTTP_BAD_REQUEST', message: 'Not allowed in the query parameter "search".' } },
});

const LISTS = [
  ['users', 'GET /api/v1/users', (search: string) => UsersApi.fetchMergedUsers({ search }), { users: [], totalCount: 0 }],
  ['groups', 'GET /api/v1/userGroups', (search: string) => GroupsApi.listGroups({ search }), { groups: [], totalCount: 0 }],
  ['group members', 'GET /api/v1/userGroups/g1/users', (search: string) => GroupsApi.getGroupUsers('g1', { search }), { users: [], totalCount: 0 }],
  ['teams', 'GET /api/v1/teams/user/teams', (search: string) => TeamsApi.listTeams({ search }), { teams: [], totalCount: 0 }],
  ['team members', 'GET /api/v1/teams/t1/users', (search: string) => TeamsApi.getTeamUsers('t1', { search }), { members: [], totalCount: 0 }],
] as const;

beforeEach(() => {
  useToastStore.getState().clearAll();
  useAuthStore.setState({ accessToken: jwtExpiringIn(3600, { userId: 'u1', orgId: 'o1' }) });
});

describe.each(LISTS)('searching %s', (_name, route, search, empty) => {
  it.each(['<b>', 'onclick=x', 'javascript:x', '&lt;script', '%s'])('for %s finds nothing and shows no error', async (text) => {
    fakeApi({ [route]: refusal(400) });
    expect(await search(text)).toEqual(empty);
    expect(toasts()).toHaveLength(0);
  });

  it('still fails for a 400 on ordinary text, and for any other failure', async () => {
    fakeApi({ [route]: refusal(400) });
    for (const text of ['rita', 'R&D', 'a: b', '100%', 'a < b', 'x=1']) {
      useToastStore.getState().clearAll();
      await expect(search(text)).rejects.toMatchObject({ statusCode: 400 });
      expect(toasts()).toHaveLength(1);
    }
    fakeApi({ [route]: refusal(500) });
    await expect(search('<b>')).rejects.toMatchObject({ statusCode: 500 });
  });
});
