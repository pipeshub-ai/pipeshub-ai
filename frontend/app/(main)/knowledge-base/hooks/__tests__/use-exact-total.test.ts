import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, renderHook } from '@testing-library/react';
import type { KnowledgeHubApiResponse, KnowledgeHubQueryParams } from '../../types';
import { useExactTotal, withTotal } from '../use-exact-total';

const atLeast = { limit: 50, totalItems: 12_345, totalCapped: true, exactTotalAvailable: true, hasNext: true, hasPrev: false };
const counted = (totalItems: number, totalCapped = false) => ({ pagination: { ...atLeast, totalItems, totalCapped, exactTotalAvailable: false } }) as KnowledgeHubApiResponse;

function setup() {
  const answers: { params: Partial<KnowledgeHubQueryParams>; signal: AbortSignal; resolve: (r: KnowledgeHubApiResponse) => void; reject: (e: unknown) => void }[] = [];
  const show = vi.fn();
  const { result, unmount } = renderHook(() => useExactTotal());
  const page = (params: Partial<KnowledgeHubQueryParams>, pagination = atLeast, quiet = false) => result.current(
    ['app', 'a1'], params, pagination,
    (asked, signal) => new Promise((resolve, reject) => { answers.push({ params: asked, signal, resolve, reject }); }),
    show, quiet,
  );
  return { answers, show, page, unmount };
}

afterEach(() => vi.useRealTimers());

describe('useExactTotal', () => {
  it('shows the page at once, asks for the exact total beside it, and keeps that for the later pages', async () => {
    const { answers, show, page } = setup();
    expect(page({ q: 'a', limit: 50 })).toBe(atLeast);
    expect(answers).toHaveLength(1);
    expect(answers[0].params).toEqual({ q: 'a', limit: 1, include: 'exactTotal' });

    // the next page is opened before the count is there: it is not asked for twice
    expect(page({ q: 'a', limit: 50, cursor: 'p2' })).toBe(atLeast);
    expect(answers).toHaveLength(1);

    await act(async () => answers[0].resolve(counted(4_355_491)));
    expect(show).toHaveBeenCalledWith({ totalItems: 4_355_491, totalCapped: false });
    expect(page({ q: 'a', limit: 100, cursor: 'p3' })).toMatchObject({ totalItems: 4_355_491, totalCapped: false, hasNext: true });
    expect(answers).toHaveLength(1);
  });

  it('counts again when the listing is loaded from its start, showing the known total meanwhile; not for a quiet refresh', async () => {
    const { answers, show, page } = setup();
    page({});
    await act(async () => answers[0].resolve(counted(500_000)));
    expect(page({}, atLeast, true)).toMatchObject({ totalItems: 500_000, totalCapped: false });
    expect(answers).toHaveLength(1);
    expect(page({})).toMatchObject({ totalItems: 500_000, totalCapped: false });
    expect(answers).toHaveLength(2);
    await act(async () => answers[1].resolve(counted(499_999)));
    expect(show).toHaveBeenLastCalledWith({ totalItems: 499_999, totalCapped: false });
    // the page on screen shows the older total, which was more
    expect(withTotal({ ...atLeast, totalItems: 500_000, totalCapped: false }, show.mock.lastCall![0]).totalItems).toBe(499_999);
  });

  it('ends the count of a listing that another one has replaced', async () => {
    const { answers, show, page, unmount } = setup();
    page({ q: 'a' });
    expect(page({ q: 'b' })).toBe(atLeast);
    expect(answers[0].signal.aborted).toBe(true);
    await act(async () => answers[0].resolve(counted(7)));
    expect(show).not.toHaveBeenCalled();
    expect(page({ q: 'b', cursor: 'p2' })).toBe(atLeast);
    unmount();
    expect(answers[1].signal.aborted).toBe(true);
  });

  it('ends the count when a refresh of the listing answers an exact total', async () => {
    const { answers, show, page } = setup();
    page({});
    const exact = { ...atLeast, totalItems: 900, totalCapped: false, exactTotalAvailable: false };
    expect(page({}, exact)).toBe(exact);
    expect(answers[0].signal.aborted).toBe(true);
    await act(async () => answers[0].resolve(counted(12_346, true)));
    expect(show).not.toHaveBeenCalled();
  });

  it('forgets the kept total once a page answers an exact one', async () => {
    const { answers, page } = setup();
    page({});
    await act(async () => answers[0].resolve(counted(500_000)));
    page({}, { ...atLeast, totalItems: 900, totalCapped: false, exactTotalAvailable: false });
    expect(page({ cursor: 'p2' })).toBe(atLeast);
    expect(answers).toHaveLength(2);
  });

  it('keeps "at least" when the total cannot be told, and does not ask on every page', async () => {
    const { answers, show, page } = setup();
    page({});
    await act(async () => answers[0].reject(new Error('busy')));
    expect(page({ cursor: 'p2' })).toEqual(atLeast);
    expect(answers).toHaveLength(1);
    expect(withTotal(atLeast, show.mock.calls[0][0])).toEqual(atLeast);
  });

  it('asks again once the kept total is as old as the server lets one get', async () => {
    vi.useFakeTimers();
    const { answers, page } = setup();
    page({});
    await act(async () => answers[0].resolve(counted(500_000)));
    vi.advanceTimersByTime(5 * 60_000 + 1);
    expect(page({ cursor: 'p2' })).toBe(atLeast);
    expect(answers).toHaveLength(2);
  });

  it('asks for nothing when the total is exact, or the server cannot count further', () => {
    const { answers, page } = setup();
    const exact = { ...atLeast, totalCapped: false, exactTotalAvailable: false };
    expect(page({}, exact)).toBe(exact);
    const older = { ...atLeast, exactTotalAvailable: false };
    expect(page({}, older)).toBe(older);
    expect(answers).toHaveLength(0);
  });
});
