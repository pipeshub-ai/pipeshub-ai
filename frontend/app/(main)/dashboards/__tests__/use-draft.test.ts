import { afterEach, expect, it, vi } from 'vitest';
import { act, cleanup, renderHook } from '@testing-library/react';
import { useDraft, type Draft } from '../use-draft';
import { definition, tile } from './fixtures';

const api = vi.hoisted(() => ({ preview: vi.fn(), previewResults: vi.fn() }));
vi.mock('../api', () => ({ DashboardsApi: api }));
afterEach(() => {
  cleanup();
  Object.values(api).forEach((mock) => mock.mockReset());
});

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 0)); });
const first = definition([tile({ id: 't1' })], { title: 'First' });
const second = { ...first, title: 'Second' };

/** Every draft that a render was given, not only the last: what is shown for one frame can be read and pressed. */
async function opened() {
  api.preview.mockResolvedValue({ tiles: [{ tile: 't1', status: 'ok', sentence: [{ text: 'The number of records', kind: 'plain' }] }], requests: [{ tiles: ['t1'], keyed: false }] });
  api.previewResults.mockResolvedValue({ timezone: 'UTC', tiles: [{ tile: 't1', type: 'number', status: 'ok', reason: null, value: 7, total: 7 }] });
  const given: Draft[] = [];
  const view = renderHook(({ raw, wanted }: { raw: unknown; wanted: boolean }) => {
    const { draft } = useDraft(raw, wanted);
    given.push(draft);
    return draft;
  }, { initialProps: { raw: first as unknown, wanted: true } });
  await settle();
  expect(view.result.current).toMatchObject({ phase: 'open', definition: { title: 'First' }, described: true });
  given.length = 0;
  return { ...view, given };
}

it('a draft that is not wanted any more is there in no render, and its requests are ended', async () => {
  const { given, rerender } = await opened();
  rerender({ raw: first, wanted: false });
  await settle();
  expect(given.map((draft) => draft.phase)).not.toContain('open');
  expect(api.preview.mock.calls[0][2].aborted).toBe(true);
  // Nor when it is wanted again, until it has been read again.
  api.preview.mockReturnValue(new Promise(() => {}));
  rerender({ raw: first, wanted: true });
  await settle();
  expect(given.map((draft) => draft.phase)).not.toContain('open');
});

it('another definition never stands beside what was said of the one before', async () => {
  const { given, rerender, result } = await opened();
  rerender({ raw: second, wanted: true });
  await settle();
  expect(result.current).toMatchObject({ phase: 'open', definition: { title: 'Second' } });
  expect(given.flatMap((draft) => (draft.phase === 'open' ? [draft.definition.title] : []))).not.toContain('First');
});
