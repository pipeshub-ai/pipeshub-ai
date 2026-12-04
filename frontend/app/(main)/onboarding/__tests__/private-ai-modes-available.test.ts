/** A failed or unreadable mode read hides the onboarding AI mode step (cloud stays in use). */
import { beforeEach, describe, expect, it, vi } from 'vitest';

const getStatus = vi.hoisted(() => vi.fn());
vi.mock('@/app/(main)/workspace/ai-models/api', () => ({ AiModeApi: { getStatus } }));

import { getPrivateAiModesAvailable } from '../api';

beforeEach(() => getStatus.mockReset());

describe('getPrivateAiModesAvailable', () => {
  it('is true only when the server says so', async () => {
    getStatus.mockResolvedValueOnce({ privateModesAvailable: true });
    expect(await getPrivateAiModesAvailable()).toBe(true);
    getStatus.mockResolvedValueOnce({ privateModesAvailable: false });
    expect(await getPrivateAiModesAvailable()).toBe(false);
  });

  it('is false when the read fails, as on a server without the route', async () => {
    getStatus.mockRejectedValueOnce({ statusCode: 404 });
    expect(await getPrivateAiModesAvailable()).toBe(false);
  });
});
