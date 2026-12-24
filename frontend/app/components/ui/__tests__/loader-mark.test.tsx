import { describe, expect, it } from 'vitest';
import { render } from '@testing-library/react';
import { LoaderMark, syncLoaderMark } from '../loader-mark';

describe('LoaderMark', () => {
  it("draws the loader file's nine shapes, each tied to its keyframes, hidden from assistive tech", () => {
    const { container } = render(<LoaderMark size={48} />);
    const svg = container.querySelector('svg')!;
    expect(svg.getAttribute('aria-hidden')).toBe('true');
    expect(svg.getAttribute('width')).toBe('48');
    const classes = [...svg.querySelectorAll('path')].map((p) => p.getAttribute('class'));
    expect(classes).toEqual([...Array.from({ length: 8 }, (_, i) => `loader-mark-${i}`), 'loader-mark-spin']);
  });

  it('puts a starting mark on the page clock and leaves other animations alone', () => {
    const mark = { animationName: 'loader-mark-3', startTime: 500 as number | null };
    const other = { animationName: 'fade-in', startTime: 500 as number | null };
    const el = document.createElement('div');
    (el as unknown as { getAnimations: () => unknown[] }).getAnimations = () => [mark, other];
    const event = new Event('animationstart') as AnimationEvent;
    Object.defineProperty(event, 'animationName', { value: 'loader-mark-3' });
    Object.defineProperty(event, 'target', { value: el });
    syncLoaderMark(event);
    expect(mark.startTime).toBe(0);
    expect(other.startTime).toBe(500);
  });
});
