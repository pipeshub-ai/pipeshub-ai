import { vi } from 'vitest';

/** The pins' API, for `vi.mock('@/app/components/pins/api', async () => (await import('./pins')).pinsModule)`. */
export const pinsApi = {
  list: vi.fn(async () => ({ items: [] as object[], incomplete: false })),
  pin: vi.fn(async (kind: string, id: string) => ({ kind, id, title: 'As the server names it', pinnedAt: '2026-06-01T00:00:00.000Z' })),
  unpin: vi.fn(async () => {}),
};
export const pinsModule = { PinsApi: pinsApi };
