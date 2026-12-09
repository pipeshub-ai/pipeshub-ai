import React, { useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, render, renderHook, screen } from '@testing-library/react';

import { toastBottom, useToastClearance, useToastCornerCard, useToastCornerStack } from '../toast-corner';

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
    const stack = renderHook(() => useToastCornerStack());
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
    const stack = renderHook(() => useToastCornerStack());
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

  it('writes the bottom edge as the corner, or above a composer, plus the stack below when there is one', () => {
    expect(toastBottom()).toBe('max(var(--space-4), env(safe-area-inset-bottom, 0px), calc(var(--ph-toast-clearance, 0px) + var(--space-3)))');
    expect(toastBottom({ px: 208, gaps: 2 })).toBe(
      'calc(max(var(--space-4), env(safe-area-inset-bottom, 0px), calc(var(--ph-toast-clearance, 0px) + var(--space-3))) + 208px + 2 * var(--space-3))',
    );
  });
});

describe('useToastClearance', () => {
  const clearance = () => document.documentElement.style.getPropertyValue('--ph-toast-clearance');

  /** A docked composer column whose box is `box`, with a 16px side gutter, and a toast corner whose left edge is `left`. */
  function setup(box: () => Partial<DOMRect>, left = 648) {
    vi.spyOn(window, 'innerHeight', 'get').mockReturnValue(800);
    const composer = document.createElement('div');
    composer.style.paddingRight = '16px';
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      if (this === composer) return box() as DOMRect;
      return (this.dataset.phToastProbe === undefined ? {} : { left }) as DOMRect;
    });
    return composer;
  }

  it('keeps bottom toasts above a composer that reaches under the toast corner while it shows', () => {
    let top = 680;
    // 1024 wide: the composer runs to the right edge, under the toasts.
    const composer = setup(() => ({ top, height: 800 - top, right: 1024 }));
    const hook = renderHook(({ el }) => useToastClearance(el), { initialProps: { el: composer as HTMLElement | null } });
    expect(clearance()).toBe('120px');

    top = 600;
    act(() => {
      window.dispatchEvent(new Event('resize'));
    });
    expect(clearance()).toBe('200px');

    // No composer (a viewer, or the page left): toasts go back to the corner.
    hook.rerender({ el: null });
    expect(clearance()).toBe('');
  });

  it('leaves toasts in the corner when the composer ends left of them', () => {
    let right = 1300;
    // A wide window: the centred composer ends well left of the toasts' left edge.
    const composer = setup(() => ({ top: 680, height: 120, right }), 1544);
    renderHook(() => useToastClearance(composer));
    expect(clearance()).toBe('');

    // Only its empty side gutter reaches the corner: still nothing to cover.
    right = 1560;
    act(() => {
      window.dispatchEvent(new Event('resize'));
    });
    expect(clearance()).toBe('');

    // The window narrows and the composer itself reaches under the toasts.
    right = 1561;
    act(() => {
      window.dispatchEvent(new Event('resize'));
    });
    expect(clearance()).toBe('120px');
  });

  it('ignores a composer that is not laid out', () => {
    const composer = setup(() => ({ top: 0, height: 0, right: 0 }));
    renderHook(() => useToastClearance(composer));
    expect(clearance()).toBe('');
  });

  it('lays out its corner probe inside the theme, where the toast sizes are defined', () => {
    const theme = document.createElement('div');
    theme.className = 'radix-themes';
    document.body.appendChild(theme);
    const composer = setup(() => ({ top: 680, height: 120, right: 1300 }), 1544);
    theme.appendChild(composer);
    // Outside the theme the toast's width and inset are undefined: the box would be empty, at the page's left edge.
    vi.mocked(HTMLElement.prototype.getBoundingClientRect).mockImplementation(function (this: HTMLElement) {
      if (this === composer) return { top: 680, height: 120, right: 1300 } as DOMRect;
      if (this.dataset.phToastProbe === undefined) return {} as DOMRect;
      return { left: this.parentElement === theme ? 1544 : 0 } as DOMRect;
    });
    renderHook(() => useToastClearance(composer));
    expect(clearance()).toBe('');
    theme.remove();
  });

  it('removes the corner probe it measures with', () => {
    const composer = setup(() => ({ top: 680, height: 120, right: 1024 }));
    renderHook(() => useToastClearance(composer));
    expect(document.querySelector('[data-ph-toast-probe]')).toBeNull();
  });
});
