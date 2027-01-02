import { beforeEach, describe, expect, it, vi } from 'vitest';
import { apiClient } from '@/lib/api';
import { KnowledgeHubApi } from '../api';

beforeEach(() => {
  vi.restoreAllMocks();
});

describe('searchAuthors', () => {
  it('marks the list when the server says that a source was left out, and only then', async () => {
    for (const [headers, marked] of [[{ 'x-pipeshub-sources-left-out': 'true' }, true], [{}, undefined], [undefined, undefined]] as const) {
      vi.spyOn(apiClient, 'get').mockResolvedValueOnce({ data: [{ id: 'u1', name: 'Ada' }], headers });
      const out = await KnowledgeHubApi.searchAuthors({ q: 'ada' });
      expect(out.leftOut).toBe(marked);
      expect([...out]).toEqual([{ id: 'u1', name: 'Ada', isCurrentUser: false, linked: true }]);
    }
  });
});
