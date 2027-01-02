import { beforeEach, describe, expect, it, vi } from 'vitest';
import { apiClient, streamSSERequest } from '@/lib/api';
import { ChatApi } from '../api';
import type { StreamChatRequest } from '../types';

vi.mock('@/lib/store/feature-flags-store', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/store/feature-flags-store')>()),
  useFeatureFlagsStore: { getState: () => ({ flags: {}, agentHarness: null }), setState: () => undefined },
}));

vi.mock('@/lib/api', () => ({
  apiClient: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  streamSSERequest: vi.fn(),
  streamSSEGet: vi.fn(),
}));

const people = [{ roles: ['author' as const], ids: ['u-priya'] }];
const base: StreamChatRequest = {
  query: 'pricing',
  modelKey: 'k',
  modelName: 'm',
  modelFriendlyName: 'M',
  chatMode: 'quick',
  filters: { apps: [], kb: [], people },
};
const sentBody = () => vi.mocked(streamSSERequest).mock.calls.at(-1)?.[1] as Record<string, unknown>;

beforeEach(() => {
  vi.mocked(streamSSERequest).mockReset();
  vi.mocked(streamSSERequest).mockResolvedValue(undefined as never);
  vi.mocked(apiClient.get).mockReset();
});

describe('composer filters on the chat bodies', () => {
  // Empty apps/kb name "no source" to the universal agent, which would then drop its knowledge search tools.
  it('assistant payload sends people alone, with no app selected, and no empty source lists', async () => {
    await ChatApi.streamMessage(base, {});
    expect(sentBody().filters).toEqual({ people });
  });

  it('universal agent mode (chatMode agent, no agentId) sends people without apps or kb', async () => {
    await ChatApi.streamMessage({ ...base, chatMode: 'agent' }, {});
    const filters = sentBody().filters as Record<string, unknown>;
    expect(filters).toEqual({ people });
    expect(filters).not.toHaveProperty('apps');
    expect(filters).not.toHaveProperty('kb');
  });

  it('assistant payload keeps apps and kb whenever a place is picked, as before', async () => {
    await ChatApi.streamMessage({ ...base, filters: { apps: [], kb: ['c1'], people } }, {});
    expect(sentBody().filters).toEqual({ apps: [], kb: ['c1'], people });
  });

  it('agent payload keeps {apps:[],kb:[]} and adds people', async () => {
    await ChatApi.streamMessage({ ...base, agentId: 'agent-1', chatMode: 'agent:auto' }, {});
    expect(sentBody().filters).toEqual({ apps: [], kb: [], people });
  });

  it('sends no filters when none are set, and never a date or type field', async () => {
    await ChatApi.streamMessage({ ...base, filters: { apps: [], kb: [] } }, {});
    const body = sentBody();
    expect(body).not.toHaveProperty('filters');
    for (const key of ['createdAfter', 'createdBefore', 'modifiedAfter', 'modifiedBefore', 'strictDates']) {
      expect(body).not.toHaveProperty(key);
    }
  });

  it('drops empty people clauses', async () => {
    await ChatApi.streamMessage(
      { ...base, filters: { apps: ['a1'], kb: [], people: [{ roles: ['author'], ids: [] }] } },
      {},
    );
    expect(sentBody().filters).toEqual({ apps: ['a1'], kb: [] });
  });
});

describe('composer filters on the regenerate and edit bodies', () => {
  const regen = {
    modelKey: 'k',
    modelName: 'm',
    modelFriendlyName: 'M',
    chatMode: 'quick' as const,
    filters: { apps: [], kb: [], people },
  };

  it('assistant regenerate carries people', async () => {
    await ChatApi.streamRegenerate('conv-1', 'msg-1', {}, { ...regen, query: 'edited' });
    const body = sentBody();
    expect(body.filters).toEqual({ people });
    expect(body.query).toBe('edited');
    expect(body).not.toHaveProperty('strictDates');
  });

  it('agent regenerate carries people', async () => {
    await ChatApi.streamAgentRegenerate('agent-1', 'conv-1', 'msg-1', {}, { ...regen, chatMode: 'auto' });
    expect(sentBody().filters).toEqual({ apps: [], kb: [], people });
  });
});

describe('date bounds on the chat bodies', () => {
  const dates = { createdAfter: '2026-12-01', createdBefore: '2026-12-05' };
  const regen = { modelKey: 'k', modelName: 'm', modelFriendlyName: 'M', chatMode: 'quick' as const };

  it('assistant stream sends the bounds beside filters, never inside them, with no place or person picked', async () => {
    await ChatApi.streamMessage({ ...base, filters: { apps: [], kb: [], dates } }, {});
    const body = sentBody();
    expect(body).toMatchObject(dates);
    expect(body).not.toHaveProperty('filters');
    expect(body).not.toHaveProperty('dates');
  });

  it('keeps the filters object as it was when people and a date are both set', async () => {
    await ChatApi.streamMessage({ ...base, filters: { apps: [], kb: ['c1'], people, dates: { modifiedAfter: '2026-12-01' } } }, {});
    const body = sentBody();
    expect(body.filters).toEqual({ apps: [], kb: ['c1'], people });
    expect(body.modifiedAfter).toBe('2026-12-01');
    expect(body).not.toHaveProperty('createdAfter');
  });

  it('agent stream sends them too', async () => {
    await ChatApi.streamMessage({ ...base, agentId: 'agent-1', chatMode: 'agent:auto', filters: { apps: [], kb: [], dates } }, {});
    expect(sentBody()).toMatchObject({ ...dates, filters: { apps: [], kb: [] } });
  });

  it('assistant and agent regenerate send them, and drop blank values', async () => {
    await ChatApi.streamRegenerate('conv-1', 'msg-1', {}, { ...regen, filters: { apps: [], kb: [], dates: { ...dates, modifiedBefore: ' ' } } });
    expect(sentBody()).toMatchObject(dates);
    expect(sentBody()).not.toHaveProperty('modifiedBefore');
    await ChatApi.streamAgentRegenerate('agent-1', 'conv-1', 'msg-1', {}, { ...regen, chatMode: 'auto', filters: { apps: [], kb: [], dates } });
    expect(sentBody()).toMatchObject(dates);
  });
});

describe('date bounds on the durable admission body (/runs)', () => {
  const dates = { createdAfter: '2026-12-01', createdBefore: '2026-12-05' };
  const run = { agentId: undefined, sessionId: 'conv-1', runId: 'run-1' } as never;
  const posted = () => vi.mocked(apiClient.post).mock.calls.at(-1) as [string, Record<string, unknown>, unknown];

  beforeEach(() => {
    vi.mocked(apiClient.post).mockReset();
    vi.mocked(apiClient.post).mockResolvedValue({ data: { admission: { queued: { messageSeq: 1 } } } } as never);
  });

  it('sends the bounds beside filters, never inside them', async () => {
    await ChatApi.steerDurableRun({ ...base, filters: { apps: [], kb: [], dates } }, run);
    const [url, body] = posted();
    expect(url).toBe('/api/v1/conversations/conv-1/runs');
    expect(body).toMatchObject(dates);
    expect(body.filters).not.toHaveProperty('dates');
    expect(body.filters).not.toHaveProperty('createdAfter');
  });

  it('an agent turn sends them too, and drops blank values', async () => {
    await ChatApi.steerDurableRun(
      { ...base, agentId: 'agent-1', chatMode: 'agent:auto', filters: { apps: [], kb: [], dates: { ...dates, modifiedAfter: ' ' } } },
      { ...(run as object), agentId: 'agent-1' } as never,
    );
    const [url, body] = posted();
    expect(url).toBe('/api/v1/agents/agent-1/conversations/conv-1/runs');
    expect(body).toMatchObject(dates);
    expect(body).not.toHaveProperty('modifiedAfter');
  });

  it('sends no date field when none is set', async () => {
    await ChatApi.steerDurableRun(base, run);
    const [, body] = posted();
    for (const key of ['createdAfter', 'createdBefore', 'modifiedAfter', 'modifiedBefore']) expect(body).not.toHaveProperty(key);
  });
});

describe('ChatApi.searchPeople', () => {
  it('asks /search/people with the prefix and the agent', async () => {
    vi.mocked(apiClient.get).mockResolvedValueOnce({ data: [{ id: 'p1', name: 'Arjun Rao', isCurrentUser: false }] });
    const out = await ChatApi.searchPeople({ q: 'ar', agentKey: 'agent-1' });
    expect(vi.mocked(apiClient.get).mock.calls[0][0]).toBe('/api/v1/search/people');
    expect(vi.mocked(apiClient.get).mock.calls[0][1]).toMatchObject({ params: { q: 'ar', agentKey: 'agent-1', limit: 20, members: true } });
    expect(out).toEqual([{ id: 'p1', name: 'Arjun Rao', isCurrentUser: false, linked: true }]);
  });

  it('leaves agentKey out in the assistant and drops malformed rows', async () => {
    vi.mocked(apiClient.get).mockResolvedValueOnce({ data: [{ id: 'p1', name: 'A' }, { name: 'no id' }, null] });
    const out = await ChatApi.searchPeople({ q: '' });
    expect(vi.mocked(apiClient.get).mock.calls[0][1]).toMatchObject({ params: { q: '', limit: 20, members: true } });
    expect((vi.mocked(apiClient.get).mock.calls[0][1] as { params: object }).params).not.toHaveProperty('agentKey');
    expect(out).toEqual([{ id: 'p1', name: 'A', isCurrentUser: false, linked: true }]);
  });

  it('reads a { people: [...] } envelope too', async () => {
    vi.mocked(apiClient.get).mockResolvedValueOnce({ data: { people: [{ id: 'p1', name: 'A', isCurrentUser: true }] } });
    expect(await ChatApi.searchPeople({ q: 'a1' })).toEqual([{ id: 'p1', name: 'A', isCurrentUser: true, linked: true }]);
  });

  it('keeps linked false for a member listed with nothing readable', async () => {
    vi.mocked(apiClient.get).mockResolvedValueOnce({ data: [{ id: 'u1', name: 'Bo', isCurrentUser: false, linked: false }] });
    expect(await ChatApi.searchPeople({ q: 'bo' })).toEqual([{ id: 'u1', name: 'Bo', isCurrentUser: false, linked: false }]);
  });

  it('marks the list when the server says that a source was left out, and only then', async () => {
    const data = [{ id: 'p1', name: 'A' }];
    for (const [headers, marked] of [[{ 'x-pipeshub-sources-left-out': 'true' }, true], [{}, undefined], [undefined, undefined]] as const) {
      vi.mocked(apiClient.get).mockResolvedValueOnce({ data, headers });
      const out = await ChatApi.searchPeople({ q: 'ar' });
      expect(out.leftOut).toBe(marked);
      expect([...out]).toEqual([{ id: 'p1', name: 'A', isCurrentUser: false, linked: true }]);
    }
  });

  it('lets an error reach the picker, which shows it', async () => {
    vi.mocked(apiClient.get).mockRejectedValueOnce(new Error('boom'));
    await expect(ChatApi.searchPeople({ q: 'ar' })).rejects.toThrow('boom');
  });
});
