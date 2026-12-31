import { afterEach, describe, expect, it, vi } from 'vitest';
import { DashboardsApi } from '../api';

const post = vi.hoisted(() => vi.fn());
vi.mock('@/lib/api', () => ({ apiClient: { post } }));
afterEach(() => post.mockReset());

describe('saving a suggestion', () => {
  // Hours apart and a second apart: only the server knows whether this request made it.
  it.each([
    [{ repeated: true }, 1_000, true],
    [{}, 3_600_000, false],
  ])('says that it was there before when the server says so, whatever the times (%o)', async (said, age, before) => {
    const now = Date.now();
    post.mockResolvedValue({ data: { id: 'd-7', version: 1, createdAt: new Date(now - age).toISOString(), ...said }, headers: { date: new Date(now).toUTCString() } });
    expect((await DashboardsApi.create({ definition: {} }, 'dpr_1')).savedBefore).toBe(before);
    expect(post.mock.calls[0][2]).toMatchObject({ headers: { 'Idempotency-Key': 'dpr_1' } });
  });
});
