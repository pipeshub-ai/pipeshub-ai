import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import type { StreamChatRequest } from '../types';

// A config that has no request hook at all must send the bodies it sent before the hook existed: the same bodies as a
// config whose hook adds nothing, and nothing from the hook's name.
const base: StreamChatRequest = {
  query: 'hello',
  modelKey: 'k',
  modelName: 'm',
  modelFriendlyName: 'M',
  chatMode: 'quick',
  filters: { apps: [], kb: [] },
  conversationId: 'conv-1',
};

async function bodies(withHook: boolean): Promise<string[]> {
  vi.resetModules();
  const apiMock = {
    apiClient: { get: vi.fn(), post: vi.fn().mockResolvedValue({ data: { admission: null, results: [] } }), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
    streamSSERequest: vi.fn().mockResolvedValue(undefined),
    streamSSEGet: vi.fn(),
  };
  vi.doMock('@/lib/api', () => apiMock);
  vi.doMock('@/config', async (importOriginal) => {
    const { requestExtras: _hook, ...rest } = await importOriginal<typeof import('@/config')>();
    return withHook ? { ...rest, requestExtras: () => ({}) } : rest;
  });
  const { ChatApi } = await import('../api');
  await ChatApi.streamMessage(base, {});
  await ChatApi.streamMessage({ ...base, agentId: 'agent-1', chatMode: 'agent' }, {});
  await ChatApi.streamRegenerate('conv-1', 'msg-1', {}, { ...base });
  await ChatApi.steerDurableRun({ ...base, agentId: 'agent-1' }, { agentId: 'agent-1', sessionId: 's1', runId: 'r1' } as never);
  await ChatApi.search({ query: 'q', limit: 10, filters: { apps: [], kb: [] } });
  // A request's idempotency key is random by design; everything else must match.
  const sent = (body: unknown) => JSON.stringify(body).replace(/"idempotencyKey":"[^"]+"/, '"idempotencyKey":"K"');
  return [
    ...apiMock.streamSSERequest.mock.calls.map((c) => sent(c[1])),
    ...apiMock.apiClient.post.mock.calls.map((c) => sent(c[1])),
  ];
}

describe('a config with no request hook', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-01-01T00:00:00Z'));
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.doUnmock('@/config');
    vi.doUnmock('@/lib/api');
  });

  it('sends exactly the bodies a config whose hook adds nothing sends', async () => {
    const without = await bodies(false);
    const withEmpty = await bodies(true);
    expect(without.length).toBeGreaterThanOrEqual(5);
    expect(without).toEqual(withEmpty);
  }, 60_000);

  it('does not throw and adds nothing to a search body', async () => {
    const sent = (await bodies(false)).at(-1) as string;
    expect(JSON.parse(sent)).toEqual({ query: 'q', limit: 10, filters: { apps: [], kb: [] } });
  }, 60_000);
});
