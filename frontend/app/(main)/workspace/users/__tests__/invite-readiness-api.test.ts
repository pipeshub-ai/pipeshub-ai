import { beforeEach, describe, expect, it, vi } from 'vitest';

const get = vi.fn();
vi.mock('@/lib/api', () => ({
  apiClient: { get: (...args: unknown[]) => get(...args), post: vi.fn(), delete: vi.fn() },
}));

import { UsersApi } from '../api';

const refusal = { code: 'SETUP_REQUIRED', details: { missing: ['embedding'] } };

describe('UsersApi.isInviteReady', () => {
  beforeEach(() => get.mockReset());

  it('asks the server quietly, and answers true when an invitation would go out', async () => {
    get.mockResolvedValueOnce({ data: { ready: true } });
    expect(await UsersApi.isInviteReady()).toBe(true);
    expect(get).toHaveBeenCalledWith('/api/v1/users/invite-readiness', { suppressErrorToast: true });
  });

  it('answers false for a setup refusal, whose card the API client has already opened', async () => {
    get.mockRejectedValueOnce(refusal);
    expect(await UsersApi.isInviteReady()).toBe(false);
  });

  it('answers false for a request cancelled with the account that asked it', async () => {
    get.mockRejectedValueOnce({ type: 'REQUEST_CANCELLED', message: 'cancelled' });
    expect(await UsersApi.isInviteReady()).toBe(false);
  });

  it('answers true for any other failure: the invite routes still refuse what they must', async () => {
    get.mockRejectedValueOnce(new Error('network'));
    expect(await UsersApi.isInviteReady()).toBe(true);
  });
});
