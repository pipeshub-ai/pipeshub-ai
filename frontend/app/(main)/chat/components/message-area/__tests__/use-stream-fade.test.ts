import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, renderHook } from '@testing-library/react';
import { textRanges, useStreamFade } from '../use-stream-fade';

describe('textRanges', () => {
  it('maps text offsets onto the text nodes they fall in, across elements', () => {
    const root = document.createElement('div');
    root.innerHTML = '<p>Hello <b>big</b> world</p><p>next</p>';
    const text = (r: Range) => r.toString();
    expect(textRanges(root, [[4, 8]]).map(text)).toEqual(['o bi']);
    expect(textRanges(root, [[0, 2], [10, 17]]).map(text)).toEqual(['He', 'worldne']);
    expect(textRanges(root, [[15, 19]]).map(text)).toEqual(['next']);
    expect(textRanges(root, [])).toEqual([]);
  });
});

describe('useStreamFade', () => {
  class FakeHighlight {
    ranges: Range[];
    constructor(...ranges: Range[]) {
      this.ranges = ranges;
    }
  }
  let now = 0;
  let frames: FrameRequestCallback[] = [];
  let highlights = new Map<string, FakeHighlight>();

  /** An answer whose drawn paragraphs the test sets, one render each. */
  const mountAnswer = () => {
    const root = document.createElement('div');
    const box = { current: root };
    const put = (paragraphs: string[]) =>
      root.replaceChildren(
        ...paragraphs.map((text) => {
          const p = document.createElement('p');
          p.textContent = text;
          return p;
        }),
      );
    const { rerender } = renderHook(({ streaming }) => useStreamFade(box, streaming), { initialProps: { streaming: false } });
    return (paragraphs: string[], streaming = true) => {
      put(paragraphs);
      rerender({ streaming });
    };
  };
  const frame = (ms = 16) => {
    now += ms;
    const pending = frames;
    frames = [];
    for (const cb of pending) cb(now);
  };
  const fading = (stage: string) => highlights.get(stage)?.ranges.map((r) => r.toString());

  beforeEach(() => {
    now = 1000;
    frames = [];
    highlights = new Map();
    vi.spyOn(performance, 'now').mockImplementation(() => now);
    vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => frames.push(cb));
    vi.stubGlobal('cancelAnimationFrame', () => {});
    vi.stubGlobal('CSS', { highlights });
    vi.stubGlobal('Highlight', FakeHighlight);
  });
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('fades in what each render adds, then asks for no more frames', () => {
    const draw = mountAnswer();
    draw(['Hello']);
    expect(frames).toHaveLength(0);
    draw(['Hello big world']);
    frame();
    expect(fading('stream-fresh-1')).toEqual([' big world']);
    frame(100);
    expect(fading('stream-fresh-1')).toBeUndefined();
    expect(fading('stream-fresh-2')).toEqual([' big world']);
    frame(300);
    expect(highlights.size).toBe(0);
    expect(frames).toHaveLength(0);
  });

  it('keeps fading when a shorter text replaces the answer and grows past its old length', () => {
    const draw = mountAnswer();
    draw(['Part one. ']);
    draw(['Part one. ', 'Part two, thirty letters long.']);
    draw(['New ']);
    draw(['New a']);
    draw(['New an', 'swer that runs on well past where the first one ended.']);
    expect(() => frame()).not.toThrow();
    expect(fading('stream-fresh-1')).toEqual(['a', 'nswer that runs on well past where the first one ended.']);
    // The loop goes on to its end, so no word stays blurred.
    frame(400);
    expect(highlights.size).toBe(0);
    expect(frames).toHaveLength(0);
  });

  it('cuts a span the shorter text ends inside', () => {
    const draw = mountAnswer();
    draw(['Hello']);
    draw(['Hello big world']);
    draw(['Hello big']);
    draw(['Hello big day']);
    frame();
    expect(fading('stream-fresh-1')).toEqual([' big', ' day']);
  });

  it('drops what still fades from the stream before when a new one starts', () => {
    const draw = mountAnswer();
    draw(['Part one. ']);
    draw(['Part one. ', 'Part two, thirty letters long.']);
    draw(['Part one. ', 'Part two, thirty letters long.'], false);
    draw(['New ']);
    draw(['New a']);
    draw(['New an', 'swer that runs on well past where the first one ended.']);
    expect(() => frame()).not.toThrow();
    expect(fading('stream-fresh-1')).toEqual(['a', 'nswer that runs on well past where the first one ended.']);
  });
});
