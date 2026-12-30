import { describe, expect, it, vi } from 'vitest';

const post = vi.fn();
vi.mock('@/lib/api', async () => {
  const { ErrorType } = await import('@/lib/api/api-error');
  return { apiClient: { post: (...args: unknown[]) => post(...args) }, ErrorType };
});
vi.mock('@/lib/i18n', () => ({ i18n: { t: (key: string) => key } }));

import { GraphApi } from '../api';

describe('GraphApi.readLines', () => {
  it('stitches the blocks of a range read in order, a gap as blank lines', async () => {
    post.mockResolvedValueOnce({ data: { web_url: 'u', blocks: [
      { start_line: 10, end_line: 11, code: 'a\nb' },
      { start_line: 14, end_line: 15, code: 'e\nf' },
    ] } });
    const out = await GraphApi.readLines('r', 10, 15, false);
    expect(out).toEqual({ startLine: 10, code: 'a\nb\n\n\ne\nf', webUrl: 'u' });
    // The highlighted line (14) is the fifth line of the preview.
    expect(out!.code.split('\n')[14 - out!.startLine]).toBe('e');
  });
  it('keeps one block as it is and gives null for none', async () => {
    post.mockResolvedValueOnce({ data: { blocks: [{ start_line: 3, end_line: 4, code: 'x\ny' }] } });
    expect(await GraphApi.readLines('r', 3, 4, false)).toEqual({ startLine: 3, code: 'x\ny', webUrl: undefined });
    post.mockResolvedValueOnce({ data: { blocks: [] } });
    expect(await GraphApi.readLines('r', 3, 4, false)).toBeNull();
  });
});
