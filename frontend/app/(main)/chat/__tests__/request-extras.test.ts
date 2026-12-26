import { describe, it, expect, beforeEach, vi } from 'vitest';
import { apiClient, streamSSERequest } from '@/lib/api';
import { ChatApi } from '../api';
import type { StreamChatRequest } from '../types';

// What the request hook returns in a build that adds fields; null runs the hook this build ships.
const extras = vi.hoisted(() => ({ current: null as Record<string, unknown> | null }));

vi.mock('@/config', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/config')>();
  return { ...actual, requestExtras: () => extras.current ?? actual.requestExtras() };
});

vi.mock('@/lib/api', () => ({
  apiClient: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  streamSSERequest: vi.fn(),
  streamSSEGet: vi.fn(),
}));

const base: StreamChatRequest = {
  query: 'hello',
  modelKey: 'k',
  modelName: 'm',
  modelFriendlyName: 'M',
  chatMode: 'quick',
  filters: { apps: [], kb: [] },
  conversationId: 'conv-1',
};

const streamBody = () => vi.mocked(streamSSERequest).mock.calls.at(-1)?.[1] as Record<string, unknown>;
const postBody = () => vi.mocked(apiClient.post).mock.calls.at(-1)?.[1] as Record<string, unknown>;

const EXTRA = { extraField: { ids: ['a'] } };

beforeEach(() => {
  extras.current = null;
  vi.mocked(streamSSERequest).mockReset().mockResolvedValue(undefined as never);
  vi.mocked(apiClient.post).mockReset().mockResolvedValue({ data: { admission: null, results: [] } } as never);
});

// One send of each kind of request body the chat and search pages build.
const sends: [string, () => Promise<unknown>, () => Record<string, unknown>][] = [
  ['an assistant stream', () => ChatApi.streamMessage(base, {}), streamBody],
  ['an agent stream', () => ChatApi.streamMessage({ ...base, agentId: 'agent-1', chatMode: 'agent' }, {}), streamBody],
  ['an assistant regenerate', () => ChatApi.streamRegenerate('conv-1', 'msg-1', {}, { ...base }), streamBody],
  [
    'an agent regenerate',
    () => ChatApi.streamAgentRegenerate('agent-1', 'conv-1', 'msg-1', {}, { ...base, chatMode: 'auto' } as never),
    streamBody,
  ],
  [
    'a durable admission',
    () => ChatApi.steerDurableRun({ ...base, agentId: 'agent-1' }, { agentId: 'agent-1', sessionId: 's1', runId: 'r1' } as never),
    postBody,
  ],
  ['a search', () => ChatApi.search({ query: 'q', limit: 10, filters: { apps: [], kb: [] } }), postBody],
];

describe.each(sends)('request extras in %s', (_name, send, body) => {
  it('adds nothing by default', async () => {
    await send();
    expect(body()).not.toHaveProperty('extraField');
  });

  it('sends the same fields as it did before the hook existed', async () => {
    await send();
    const withDefault = Object.keys(body()).sort();
    extras.current = {};
    await send();
    expect(Object.keys(body()).sort()).toEqual(withDefault);
  });

  it('carries the fields a build adds', async () => {
    extras.current = EXTRA;
    await send();
    expect(body().extraField).toEqual({ ids: ['a'] });
  });
});

describe('requestExtras default', () => {
  it('is an empty object', async () => {
    const { requestExtras } = await vi.importActual<typeof import('@/config')>('@/config');
    expect(requestExtras()).toEqual({});
  });
});

describe('request extras win over the optional fields of a regenerate', () => {
  it('an assistant regenerate keeps the hook\'s value for a field it also sets', async () => {
    extras.current = { tools: [] };
    await ChatApi.streamRegenerate('conv-1', 'msg-1', {}, { ...base, agentStreamTools: ['tool-a'] });
    expect(streamBody().tools).toEqual([]);
  });

  it('an agent regenerate keeps the hook\'s value for a field it also sets', async () => {
    extras.current = { tools: [] };
    await ChatApi.streamAgentRegenerate('agent-1', 'conv-1', 'msg-1', {}, { ...base, chatMode: 'auto', tools: ['tool-a'] } as never);
    expect(streamBody().tools).toEqual([]);
  });

  it('without extras the optional field is sent as it was', async () => {
    await ChatApi.streamRegenerate('conv-1', 'msg-1', {}, { ...base, agentStreamTools: ['tool-a'] });
    expect(streamBody().tools).toEqual(['tool-a']);
  });
});
