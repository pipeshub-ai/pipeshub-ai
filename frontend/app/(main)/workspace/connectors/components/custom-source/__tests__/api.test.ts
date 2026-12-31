import { beforeEach, describe, expect, it, vi } from 'vitest';

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), delete: vi.fn() }));
vi.mock('@/lib/api', () => ({ apiClient: http }));

import { CustomSourceApi, pushAddresses } from '../api';

beforeEach(() => {
  for (const fn of Object.values(http)) fn.mockReset();
});

describe('CustomSourceApi', () => {
  it('creates a team source with no auth settings, and answers its id', async () => {
    http.post.mockResolvedValue({ data: { connector: { connectorId: 'src-9' } } });
    await expect(CustomSourceApi.create('CRM')).resolves.toBe('src-9');
    expect(http.post).toHaveBeenCalledWith('/api/v1/connectors', {
      connectorType: 'Custom Source',
      instanceName: 'CRM',
      scope: 'team',
      authType: 'NONE',
      config: { auth: {} },
    }, { suppressErrorToast: true });
  });

  it('refuses an answer with no id', async () => {
    http.post.mockResolvedValue({ data: {} });
    await expect(CustomSourceApi.create('CRM')).rejects.toThrow();
  });

  it.each([
    ['problems', () => CustomSourceApi.problems('s', null)],
    ['held addresses', () => CustomSourceApi.heldEmails('s', null)],
    ['credentials', () => CustomSourceApi.listCredentials('s')],
  ])('never reads an unexpected answer as no %s', async (_name, read) => {
    http.get.mockResolvedValue({ data: { somethingElse: [] } });
    await expect(read()).rejects.toThrow();
  });

  it('pages by cursor and encodes ids', async () => {
    http.get.mockResolvedValue({ data: { heldEmails: [], nextCursor: 'n', hasMore: true } });
    await expect(CustomSourceApi.heldEmails('a/b', 'c')).resolves.toEqual({ items: [], nextCursor: 'n' });
    expect(http.get).toHaveBeenCalledWith('/api/v1/connectors/a%2Fb/ingest-admin/held-emails', {
      params: { cursor: 'c' },
      suppressErrorToast: true,
    });
  });

  it('gives the two addresses a program needs', () => {
    expect(pushAddresses('src-1')).toEqual({
      token: `${window.location.origin}/api/v1/oauth2/token`,
      push: `${window.location.origin}/api/v1/connectors/src-1/ingest`,
    });
  });

});
