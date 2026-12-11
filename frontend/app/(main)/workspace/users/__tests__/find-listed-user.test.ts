import { beforeEach, describe, expect, it, vi } from 'vitest';

const get = vi.hoisted(() => vi.fn());

vi.mock('@/lib/api', () => ({
  apiClient: { get, post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}));

const { UsersApi } = await import('../api');

const ZOE = '507f1f77bcf86cd799439011';
const row = (userId: string, email: string) => ({ id: userId, userId, email, name: 'Zoe', hasLoggedIn: true, isActive: true });

beforeEach(() => { get.mockReset(); });

describe('UsersApi.findListedUser: a "View profile" link to someone not on the first page', () => {
  it("finds the person's list row by their email", async () => {
    get.mockImplementation(async (url: unknown, config?: { params?: { search?: string } }) =>
      String(url).endsWith(`/${ZOE}`)
        ? { data: { _id: ZOE, email: 'zoe@acme.test' } }
        : { data: { users: config?.params?.search === 'zoe@acme.test' ? [row('other', 'zoe.b@acme.test'), row(ZOE, 'zoe@acme.test')] : [] } },
    );
    expect(await UsersApi.findListedUser(ZOE)).toMatchObject({ userId: ZOE, email: 'zoe@acme.test' });
  });

  it('null when the person is not listed, has no email, or a lookup fails', async () => {
    get.mockImplementation(async (url: unknown) => (String(url).endsWith(`/${ZOE}`) ? { data: { _id: ZOE, email: 'zoe@acme.test' } } : { data: { users: [] } }));
    expect(await UsersApi.findListedUser(ZOE)).toBeNull();
    get.mockResolvedValue({ data: { _id: ZOE } });
    expect(await UsersApi.findListedUser(ZOE)).toBeNull();
    get.mockImplementation(async () => {
      throw new Error('404');
    });
    expect(await UsersApi.findListedUser(ZOE)).toBeNull();
  });
});
