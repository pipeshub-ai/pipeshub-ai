import { describe, expect, it, vi } from 'vitest';
import { placeAdded, SHIMMER_WAVE_MS_PER_PX, syncShimmer } from '../shimmer-clock';

type FakeAnimation = { animationName: string; startTime: number | null; effect: { updateTiming: ReturnType<typeof vi.fn> } };
const animation = (animationName: string): FakeAnimation => ({ animationName, startTime: 900, effect: { updateTiming: vi.fn() } });

function started(name: string, animations: FakeAnimation[], top = 0) {
  const el = document.createElement('div');
  (el as unknown as { getAnimations: () => unknown[] }).getAnimations = () => animations;
  el.getBoundingClientRect = () => ({ top }) as DOMRect;
  const event = new Event('animationstart') as AnimationEvent;
  Object.defineProperty(event, 'animationName', { value: name });
  Object.defineProperty(event, 'target', { value: el });
  syncShimmer(event);
}

describe('shimmer clock', () => {
  it('puts a starting pulse on the page clock by its height on the page, dropping its own delay', () => {
    const top = animation('shimmer-pulse');
    const lower = animation('shimmer-pulse');
    const fade = animation('fade-in');
    started('shimmer-pulse', [top, fade], 0);
    started('shimmer-pulse', [lower], 120);
    expect(top.startTime).toBe(0);
    // Two 60px rows down: 160ms behind, so the pulse runs top to bottom
    expect(lower.startTime).toBeCloseTo(120 * SHIMMER_WAVE_MS_PER_PX);
    expect(lower.startTime).toBe(160);
    expect(top.effect.updateTiming).toHaveBeenCalledWith({ delay: 0 });
    expect(fade.startTime).toBe(900);
    expect(fade.effect.updateTiming).not.toHaveBeenCalled();
  });

  it('ignores other animations starting', () => {
    const pulse = animation('shimmer-pulse');
    started('fade-in', [pulse]);
    expect(pulse.startTime).toBe(900);
  });
});

describe('shimmer clock, for skeletons entering the page', () => {
  it('places each added pulse before it is drawn, once, also inside an added subtree', () => {
    const outer = animation('shimmer-pulse');
    const inner = animation('shimmer-pulse');
    const host = document.createElement('div');
    host.className = 'skeleton-shimmer';
    const child = document.createElement('div');
    child.style.animation = 'shimmer-pulse 1.4s ease-in-out infinite';
    host.appendChild(child);
    (host as unknown as { getAnimations: () => unknown[] }).getAnimations = () => [outer];
    (child as unknown as { getAnimations: () => unknown[] }).getAnimations = () => [inner];
    host.getBoundingClientRect = () => ({ top: 60 }) as DOMRect;
    child.getBoundingClientRect = () => ({ top: 120 }) as DOMRect;
    const added = [{ addedNodes: [host] }] as unknown as MutationRecord[];
    placeAdded(added);
    expect(outer.startTime).toBe(80);
    expect(inner.startTime).toBe(160);
    expect(outer.effect.updateTiming).toHaveBeenCalledWith({ delay: 0 });
    // Moved and seen again: not placed again, so it does not jump
    host.getBoundingClientRect = () => ({ top: 600 }) as DOMRect;
    placeAdded(added);
    expect(outer.startTime).toBe(80);
  });
});
