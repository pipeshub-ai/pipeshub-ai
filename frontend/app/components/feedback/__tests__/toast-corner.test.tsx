import React, { useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, render, renderHook, screen } from '@testing-library/react';

import { toastBottom, useToastCornerCard, useToastCornerStack } from '../toast-corner';

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

/** A toast card of `height` px that a host puts in the corner while `shown`; it prints what it sits above (px+gaps). */
function Card({ name, height, shown = true }: { name: string; height: number; shown?: boolean }) {
  const [el, setEl] = useState<HTMLDivElement | null>(null);
  const above = useToastCornerCard(shown ? el : null);
  return (
    <div ref={setEl} data-height={height} data-testid={name}>
      {`${above.px}+${above.gaps}`}
    </div>
  );
}

const above = (name: string) => screen.getByTestId(name).textContent;

describe('the toast corner', () => {
  it('stacks cards upward in the order they arrived, a --space-3 gap apart, with the app toast above them all', () => {
    vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockImplementation(function (this: HTMLElement) {
      return Number(this.dataset.height ?? 0);
    });
    const stack = renderHook(() => useToastCornerStack(false));
    const page = render(<Card key="first" name="first" height={88} />);
    expect(above('first')).toBe('0+0');
    expect(stack.result.current).toEqual({ px: 88, gaps: 1 });

    page.rerender(
      <>
        <Card key="first" name="first" height={88} />
        <Card key="second" name="second" height={120} />
      </>,
    );
    expect([above('first'), above('second')]).toEqual(['0+0', '88+1']);
    expect(stack.result.current).toEqual({ px: 208, gaps: 2 });

    // The first one goes: the other drops to the corner.
    page.rerender(<Card key="second" name="second" height={120} />);
    expect(above('second')).toBe('0+0');
    expect(stack.result.current).toEqual({ px: 120, gaps: 1 });
  });

  it('keeps a card that is on its way out where it was, without holding room for it', () => {
    vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockImplementation(function (this: HTMLElement) {
      return Number(this.dataset.height ?? 0);
    });
    const stack = renderHook(() => useToastCornerStack(false));
    const page = render(
      <>
        <Card key="first" name="first" height={88} />
        <Card key="second" name="second" height={120} />
      </>,
    );
    expect(above('second')).toBe('88+1');
    act(() => {
      page.rerender(
        <>
          <Card key="first" name="first" height={88} />
          <Card key="second" name="second" height={120} shown={false} />
        </>,
      );
    });
    expect(above('second')).toBe('88+1');
    expect(stack.result.current).toEqual({ px: 88, gaps: 1 });
  });

  it('puts every card and the app toast above a composer that reaches under the corner, and leaves the corner to them otherwise', () => {
    vi.useFakeTimers();
    window.innerWidth = 1440;
    window.innerHeight = 900;
    vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockImplementation(function (this: HTMLElement) {
      return Number(this.dataset.height ?? 0);
    });
    let box = { right: 1236, top: 728, bottom: 861, height: 133 };
    const shell = document.createElement('div');
    shell.setAttribute('data-composer-shell', '');
    shell.getBoundingClientRect = () => box as DOMRect;
    document.body.append(shell);
    try {
      const stack = renderHook(() => useToastCornerStack(true));
      render(<Card name="card" height={88} />);
      // The card's bottom edge: 16 px + 156 px + a --space-3 gap, over the composer's top at 172 px.
      expect(above('card')).toBe('156+1');
      expect(stack.result.current).toEqual({ px: 244, gaps: 2 });

      // A side panel opens and the composer ends left of the corner.
      box = { ...box, right: 1000 };
      act(() => vi.advanceTimersByTime(250));
      expect(above('card')).toBe('0+0');

      // A new chat's composer, mid-page.
      box = { right: 1236, top: 400, bottom: 533, height: 133 };
      act(() => vi.advanceTimersByTime(250));
      expect(above('card')).toBe('0+0');
    } finally {
      shell.remove();
      vi.useRealTimers();
    }
  });

  it('writes the bottom edge as the corner, plus the stack below when there is one', () => {
    expect(toastBottom()).toBe('max(var(--space-4), env(safe-area-inset-bottom, 0px))');
    expect(toastBottom({ px: 208, gaps: 2 })).toBe(
      'calc(max(var(--space-4), env(safe-area-inset-bottom, 0px)) + 208px + 2 * var(--space-3))',
    );
  });
});
