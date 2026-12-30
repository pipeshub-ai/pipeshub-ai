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
    // A piece whose text has gone since is no piece; one that still has some is what is left of it.
    expect(textRanges(root, [[10, 17], [19, 25], [30, 40]]).map(text)).toEqual(['worldne']);
    expect(textRanges(root, [[17, 25]]).map(text)).toEqual(['xt']);
    expect(textRanges(root, [])).toEqual([]);
  });

  it('gives each piece of any division of the text', () => {
    const root = document.createElement('div');
    root.innerHTML = '<p>One <i>two</i><b></b> three</p><ul><li>four</li><li><code>fi</code>ve six</li></ul>seven';
    const all = root.textContent!;
    for (let size = 1; size <= all.length; size += 1) {
      const spans = Array.from({ length: Math.ceil(all.length / size) }, (_, i) => [i * size, Math.min(all.length, (i + 1) * size)] as const);
      expect(textRanges(root, spans).map(String)).toEqual(spans.map(([start, end]) => all.slice(start, end)));
    }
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

  it('gives the page a rule for each stage it paints, once', async () => {
    // jsdom has no constructable sheets: record what the hook would hand the browser. A fresh module has added nothing.
    const sheets: string[] = [];
    vi.stubGlobal('CSSStyleSheet', class { replaceSync(css: string) { sheets.push(css); } });
    Object.defineProperty(document, 'adoptedStyleSheets', { value: [], writable: true, configurable: true });
    vi.resetModules();
    const { useStreamFade: freshFade } = await import('../use-stream-fade');
    try {
      const root = document.createElement('div');
      root.textContent = 'Hello';
      const { rerender } = renderHook(() => freshFade({ current: root }, true));
      expect(sheets).toEqual([]);
      for (const text of ['Hello big', 'Hello big world']) {
        root.textContent = text;
        rerender();
      }
      expect(sheets).toHaveLength(1);
      expect(document.adoptedStyleSheets).toHaveLength(1);
      for (const stage of ['stream-fresh-1', 'stream-fresh-2', 'stream-fresh-3']) expect(sheets[0]).toContain(`::highlight(${stage}) {`);
    } finally {
      Reflect.deleteProperty(document, 'adoptedStyleSheets');
    }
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

  it('fades the last words of an answer that has just ended', () => {
    const draw = mountAnswer();
    draw(['Intro.']);
    draw(['Intro. The end.']);
    draw(['Intro. The end.'], false);
    frame();
    expect(fading('stream-fresh-1')).toEqual([' The end.']);
    frame(400);
    expect(highlights.size).toBe(0);
  });

  it('clears the fade after a frame that could not be drawn, and goes on with the next words', () => {
    const draw = mountAnswer();
    draw(['Intro.']);
    draw(['Intro. New']);
    frame();
    expect(highlights.size).toBe(1);
    vi.stubGlobal('Highlight', class {
      constructor() {
        throw new DOMException('The offset is larger than the node.', 'IndexSizeError');
      }
    });
    expect(() => frame(100)).toThrow();
    vi.stubGlobal('Highlight', FakeHighlight);
    frame(300);
    expect(highlights.size).toBe(0);
    draw(['Intro. New words']);
    frame();
    expect(fading('stream-fresh-1')).toEqual([' words']);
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
