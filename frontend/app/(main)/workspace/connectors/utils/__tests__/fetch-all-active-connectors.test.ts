import { beforeEach, describe, expect, it, vi } from 'vitest';

const { getActiveConnectors } = vi.hoisted(() => ({ getActiveConnectors: vi.fn() }));
vi.mock('../../api', () => ({ ConnectorsApi: { getActiveConnectors } }));

import { fetchActiveTeamConnectors } from '../../cache-keys';

const ids = (from: number, to: number) =>
  Array.from({ length: to - from + 1 }, (_, i) => ({ _key: `c${from + i}` }));

describe('the active connector list', () => {
  beforeEach(() => getActiveConnectors.mockReset());

  it('holds the connectors of every page, each once', async () => {
    getActiveConnectors
      .mockResolvedValueOnce({ success: true, connectors: ids(1, 100), pagination: { hasNext: true } })
      .mockResolvedValueOnce({ success: true, connectors: ids(100, 133), pagination: { hasNext: false } });

    const { connectors } = await fetchActiveTeamConnectors();

    expect(connectors.map((c) => c._key)).toEqual(ids(1, 133).map((c) => c._key));
    expect(getActiveConnectors.mock.calls.map((call) => call[1])).toEqual([1, 2]);
  });

  it('fails when a later page fails, rather than show part of the list as all of it', async () => {
    getActiveConnectors
      .mockResolvedValueOnce({ success: true, connectors: ids(1, 100), pagination: { hasNext: true } })
      .mockRejectedValueOnce(new Error('offline'));

    await expect(fetchActiveTeamConnectors()).rejects.toThrow('offline');
  });
});
