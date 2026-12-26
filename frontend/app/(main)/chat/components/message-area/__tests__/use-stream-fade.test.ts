import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { renderHook } from '@testing-library/react';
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
  let now = 0;
  let frames: FrameRequestCallback[] = [];
  let highlights: Map<string, { ranges: Range[] }>;
  let failing = false;
  const root = document.createElement('div');
  const box = { current: root };

  /** Runs the frames asked for until `ms` have passed; an error in one is the page's, and the next still comes. */
  const pass = (ms: number) => {
    for (const until = now + ms; now < until; ) {
      now += 16;
      const pending = frames;
      frames = [];
      for (const cb of pending) {
        try {
          cb(now);
        } catch {
          // Reported by the browser.
        }
      }
    }
  };
  /** Draws `text` as the answer while it streams, or as it ends. */
  const stream = () => {
    root.innerHTML = '<p>Intro.</p>';
    const view = renderHook(({ streaming }) => useStreamFade(box, streaming), { initialProps: { streaming: true } });
    return (html: string, streaming = true) => {
      root.innerHTML = html;
      view.rerender({ streaming });
    };
  };
  const faded = () => [...highlights.values()].flatMap((h) => h.ranges.map(String)).join('');

  beforeEach(() => {
    now = 1000;
    frames = [];
    failing = false;
    highlights = new Map();
    vi.spyOn(performance, 'now').mockImplementation(() => now);
    vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => frames.push(cb));
    vi.stubGlobal('cancelAnimationFrame', () => {});
    vi.stubGlobal('CSS', { highlights });
    vi.stubGlobal('Highlight', class {
      ranges: Range[];
      constructor(...ranges: Range[]) {
        if (failing) throw new DOMException('The offset is larger than the node.', 'IndexSizeError');
        this.ranges = ranges;
      }
    });
  });
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('fades new words in, and leaves nothing faded', () => {
    const draw = stream();
    draw('<p>Intro. New words.</p>');
    pass(16);
    expect(faded()).toBe(' New words.');
    pass(400);
    expect(highlights.size).toBe(0);
    expect(frames).toHaveLength(0);
  });

  it('fades the last words of an answer that has just ended', () => {
    const draw = stream();
    draw('<p>Intro. The end.</p>');
    pass(16);
    draw('<p>Intro. The end.</p>', false);
    pass(16);
    expect(faded()).toBe(' The end.');
    pass(400);
    expect(highlights.size).toBe(0);
  });

  it('goes on when drawn text is taken away and comes again, and leaves nothing faded', () => {
    const table = (...cells: string[]) =>
      `<p>Intro.</p><table><tr><td>Task</td><td>Owner</td></tr>${cells.length ? `<tr>${cells.map((c) => `<td>${c}</td>`).join('')}</tr>` : ''}</table>`;
    const draw = stream();
    // A row drawn, gone and drawn again piece by piece, all while its first words still fade in.
    draw(table('Landing page', 'Priya Nair'));
    pass(16);
    draw(table());
    draw(table('La'));
    draw(table('Landing page', 'Priya Nair', 'At risk'));
    pass(16);
    expect(faded()).toContain('At risk');
    pass(400);
    expect(highlights.size).toBe(0);
    draw(table('Landing page', 'Priya Nair', 'At risk', 'Late'));
    pass(16);
    expect(faded()).toBe('Late');
  });

  it('clears the fade after a frame that could not be drawn, and goes on with the next words', () => {
    const draw = stream();
    draw('<p>Intro. New</p>');
    pass(16);
    expect(highlights.size).toBe(1);
    failing = true;
    pass(120);
    failing = false;
    pass(400);
    expect(highlights.size).toBe(0);
    draw('<p>Intro. New words</p>');
    pass(16);
    expect(faded()).toBe(' words');
  });
});
