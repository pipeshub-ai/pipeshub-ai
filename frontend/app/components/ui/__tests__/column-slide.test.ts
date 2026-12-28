import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, renderHook } from '@testing-library/react';
import { slideColumn, useColumnSlide } from '../column-slide';

/** A column 360px wide with its content; `inFlow` notes whether the chat's row held it each time it was measured. */
function column() {
  const el = document.createElement('div');
  const content = document.createElement('div');
  el.append(content);
  document.body.append(el);
  el.style.position = 'relative';
  const inFlow: boolean[] = [];
  for (const [box, width] of [[el, 360], [content, 344]] as const) {
    box.getBoundingClientRect = () => {
      inFlow.push(el.style.position !== 'absolute');
      return { width } as DOMRect;
    };
  }
  const animate = vi.fn(() => ({ finished: new Promise(() => undefined), cancel: vi.fn() }));
  el.animate = animate as unknown as typeof el.animate;
  return { el, content, inFlow, animate };
}

afterEach(() => {
  cleanup();
  document.body.replaceChildren();
});

describe('slideColumn', () => {
  it('opens from nothing to its width, measured out of the row so the chat beside it is not laid out twice', () => {
    const { el, content, inFlow, animate } = column();
    slideColumn(el, 'in');
    expect(inFlow).toEqual([false, false]);
    expect(el.style.position).toBe('relative');
    expect(content.style.minWidth).toBe('344px');
    expect(animate).toHaveBeenCalledWith(
      [{ width: '0px', minWidth: '0px' }, { width: '360px', minWidth: '360px' }],
      expect.objectContaining({ duration: 240 }),
    );
  });

  it('closes from the width it has in the row', () => {
    const { el, inFlow, animate } = column();
    slideColumn(el, 'out');
    expect(inFlow).toEqual([true, true]);
    expect(animate).toHaveBeenCalledWith(
      [{ width: '360px', minWidth: '360px' }, { width: '0px', minWidth: '0px' }],
      expect.objectContaining({ duration: 200 }),
    );
  });
});

describe('useColumnSlide', () => {
  it('has the column drawn out of the row the first time only, so what measures itself inside it leaves the chat alone', () => {
    const { el, animate } = column();
    const ref = { current: el };
    const draws: boolean[] = [];
    const { rerender } = renderHook(({ open }) => draws.push(useColumnSlide(ref, open)), { initialProps: { open: true } });
    expect(draws[0]).toBe(true);
    expect(draws.slice(1)).toEqual([false]);
    expect(animate).toHaveBeenCalledTimes(1);
    draws.length = 0;
    rerender({ open: false });
    expect(draws).not.toContain(true);
    expect(animate).toHaveBeenCalledTimes(2);
  });

  it('draws a column that mounts later, as on a widened window, in the row', () => {
    const ref = { current: null };
    const { result } = renderHook(() => useColumnSlide(ref, true));
    expect(result.current).toBe(false);
  });
});
