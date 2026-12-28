import { expect, it, vi } from 'vitest';

vi.mock('@/lib/api', () => ({ apiClient: {} }));

import { KnowledgeBaseApi } from '../api';

it('a bulk delete sends at most five calls at a time and answers in the order of the selection', async () => {
  let running = 0;
  let most = 0;
  const deleteNode = vi.spyOn(KnowledgeBaseApi, 'deleteNode').mockImplementation(async ({ nodeId }) => {
    most = Math.max(most, ++running);
    await new Promise((resolve) => setTimeout(resolve, nodeId === 'rec-0' ? 20 : 1));
    running -= 1;
    if (nodeId === 'rec-3') throw new Error('refused');
    return undefined as never;
  });

  const results = await KnowledgeBaseApi.bulkDelete(
    Array.from({ length: 23 }, (_, i) => ({ id: `rec-${i}`, nodeType: 'record' as const, kbId: 'kb-1' })),
  );

  expect(most).toBe(5);
  expect(deleteNode).toHaveBeenCalledTimes(23);
  expect(results).toHaveLength(23);
  expect(results.flatMap((result, i) => (result.status === 'rejected' ? [i] : []))).toEqual([3]);
});
