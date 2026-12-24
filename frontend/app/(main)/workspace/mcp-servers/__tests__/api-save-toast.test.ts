import { describe, expect, it, vi } from 'vitest';

const apiClient = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn() }));
vi.mock('@/lib/api', () => ({ apiClient }));

import { McpServersApi } from '../api';

describe('McpServersApi saving an instance', () => {
  it('leaves the error to the form: no global toast on create or update', async () => {
    apiClient.post.mockResolvedValue({ data: { _id: 'a' } });
    apiClient.put.mockResolvedValue({ data: { _id: 'a' } });
    const payload = { name: 'n' } as never;

    await McpServersApi.createInstance(payload);
    await McpServersApi.updateInstance('a', payload);

    expect(apiClient.post.mock.calls[0][2]).toEqual({ suppressErrorToast: true });
    expect(apiClient.put.mock.calls[0][2]).toEqual({ suppressErrorToast: true });
  });
});

describe('McpServersApi reading one server\'s tools', () => {
  it('leaves what the server page explains in place without a toast, and nothing else', async () => {
    apiClient.get.mockResolvedValue({ data: { tools: [] } });
    await McpServersApi.getInstanceTools('a');
    const quiet = apiClient.get.mock.calls[0][1].suppressErrorToast;

    expect(quiet({ statusCode: 409 })).toBe(true);
    expect(quiet({ statusCode: 400, reasonCode: 'unreachable' })).toBe(true);
    expect(quiet({ statusCode: 400 })).toBe(false);
    expect(quiet({ statusCode: 502 })).toBe(false);
  });
});
