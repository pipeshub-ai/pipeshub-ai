import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, renderHook } from '@testing-library/react';
import { forFirstScreen, PAGE_OPENING, pageOpens, usePageSettled, whenPageSettled } from '../page-opening';

const LONGEST = PAGE_OPENING.afterMs + PAGE_OPENING.spreadMs;
const press = (target: EventTarget, type: string) => target.dispatchEvent(new Event(type, { bubbles: true }));

describe('what waits until the page has opened', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    document.body.innerHTML = '<div data-composer-shell=""><button id="mic"></button></div><div id="sidebar"></div>';
  });
  afterEach(() => {
    press(document, 'pointerdown');
    vi.useRealTimers();
  });

  it('runs at once where no page is opening: an embed, a page long open', () => {
    const work = vi.fn();
    whenPageSettled(work);
    expect(work).toHaveBeenCalledTimes(1);
  });

  it('waits for the page, then runs once, all of it together; from then on nothing waits', () => {
    pageOpens();
    const [first, second] = [vi.fn(), vi.fn()];
    whenPageSettled(first);
    vi.advanceTimersByTime(PAGE_OPENING.afterMs - 1);
    whenPageSettled(second);
    expect(first).not.toHaveBeenCalled();
    vi.advanceTimersByTime(PAGE_OPENING.spreadMs + 1);
    expect(first).toHaveBeenCalledTimes(1);
    expect(second).toHaveBeenCalledTimes(1);

    const later = vi.fn();
    whenPageSettled(later);
    expect(later).toHaveBeenCalledTimes(1);
    press(document, 'keydown');
    vi.advanceTimersByTime(LONGEST);
    expect(first).toHaveBeenCalledTimes(1);
  });

  it('goes on waiting when a link is pressed, and then for the chat that opens; not when the button in the link is', async () => {
    document.body.innerHTML = '<a href="/chat/?conversationId=c2"><span id="title">Plans</span><button id="more"></button></a>';
    pageOpens();
    const work = vi.fn();
    whenPageSettled(work);
    press(document.getElementById('title')!, 'pointerdown');
    let back!: () => void;
    void forFirstScreen(new Promise<void>((resolve) => (back = resolve)));
    await vi.advanceTimersByTimeAsync(LONGEST + 1_000);
    expect(work).not.toHaveBeenCalled();
    back();
    await vi.advanceTimersByTimeAsync(LONGEST);
    expect(work).toHaveBeenCalledTimes(1);

    pageOpens();
    const other = vi.fn();
    whenPageSettled(other);
    press(document.getElementById('more')!, 'pointerdown');
    expect(other).toHaveBeenCalledTimes(1);
  });

  it('counts from what waits first: a slow page whose message box comes late still opens before it is asked', () => {
    pageOpens();
    vi.advanceTimersByTime(60_000);
    const work = vi.fn();
    whenPageSettled(work);
    vi.advanceTimersByTime(PAGE_OPENING.afterMs - 1);
    expect(work).not.toHaveBeenCalled();
  });

  describe('and until the reads of the first screen are back', () => {
    /** A read that is out until it is ended. */
    function read() {
      let end!: { with: () => void; failing: () => void };
      const promise = new Promise<string>((resolve, reject) => {
        end = { with: () => resolve('rows'), failing: () => reject(new Error('away')) };
      });
      return { promise, end };
    }
    const flush = () => vi.advanceTimersByTimeAsync(0);

    it('however long a busy server takes over them: it counts from the last one, also from one that failed', async () => {
      pageOpens();
      const [lists, chat] = [read(), read()];
      const listsBack = forFirstScreen(lists.promise);
      const work = vi.fn();
      whenPageSettled(work);
      forFirstScreen(chat.promise).catch(() => undefined);
      await vi.advanceTimersByTimeAsync(15_000);
      lists.end.with();
      await expect(listsBack).resolves.toBe('rows');
      await vi.advanceTimersByTimeAsync(14_000);
      expect(work).not.toHaveBeenCalled();
      chat.end.failing();
      await flush();
      await vi.advanceTimersByTimeAsync(PAGE_OPENING.afterMs - 1);
      expect(work).not.toHaveBeenCalled();
      await vi.advanceTimersByTimeAsync(PAGE_OPENING.spreadMs + 1);
      expect(work).toHaveBeenCalledTimes(1);
    });

    it('but not for one that hangs, nor when the person turns to it, and never for one asked later', async () => {
      pageOpens();
      void forFirstScreen(read().promise);
      const work = vi.fn();
      whenPageSettled(work);
      await vi.advanceTimersByTimeAsync(PAGE_OPENING.atMostMs);
      expect(work).toHaveBeenCalledTimes(1);

      pageOpens();
      void forFirstScreen(read().promise);
      const other = vi.fn();
      whenPageSettled(other);
      press(document.body, 'keydown');
      expect(other).toHaveBeenCalledTimes(1);
      void forFirstScreen(read().promise);
      whenPageSettled(other);
      expect(other).toHaveBeenCalledTimes(2);
    });
  });

  it.each([
    ['a press anywhere', () => press(document.getElementById('sidebar')!, 'pointerdown'), true],
    ['a key', () => press(document.body, 'keydown'), true],
    ['the pointer over the message box', () => press(document.getElementById('mic')!, 'pointerover'), true],
    ['the pointer elsewhere', () => press(document.getElementById('sidebar')!, 'pointerover'), false],
  ])('%s: runs then, %s', (_what, happens, runs) => {
    pageOpens();
    const work = vi.fn();
    whenPageSettled(work);
    happens();
    expect(work).toHaveBeenCalledTimes(runs ? 1 : 0);
  });

  it('what was let go does not run', () => {
    pageOpens();
    const work = vi.fn();
    whenPageSettled(work)();
    vi.advanceTimersByTime(LONGEST);
    expect(work).not.toHaveBeenCalled();
  });

  it('tells a hook, also one that mounts after it', () => {
    pageOpens();
    const early = renderHook(() => usePageSettled());
    expect(early.result.current).toBe(false);
    act(() => vi.advanceTimersByTime(LONGEST));
    expect(early.result.current).toBe(true);
    expect(renderHook(() => usePageSettled()).result.current).toBe(true);
  });
});
