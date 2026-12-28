'use client';

import { useLayoutEffect, useRef, type RefObject } from 'react';

/** How a streamed answer's new characters come in: blurred, then soft, then plain. */
const STAGES = [
  { name: 'stream-fresh-1', until: 100, css: 'color: transparent; text-shadow: 0 0 6px var(--gray-a8);' },
  { name: 'stream-fresh-2', until: 200, css: 'color: var(--gray-a11); text-shadow: 0 0 3px var(--gray-a8);' },
  { name: 'stream-fresh-3', until: 320, css: 'color: var(--gray-a11); text-shadow: 0 0 1px var(--gray-a6);' },
] as const;

let rulesAdded = false;
/** The stages' rules, once per page. Not in globals.css: Turbopack cannot parse `::highlight`, which breaks `next dev`. */
function addRules(): void {
  if (rulesAdded || !('adoptedStyleSheets' in document)) return;
  rulesAdded = true;
  const sheet = new CSSStyleSheet();
  sheet.replaceSync(STAGES.map(({ name, css }) => `::highlight(${name}) { ${css} }`).join('\n'));
  document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet];
}

type Arrival = { start: number; end: number; at: number };

/** Ranges over `root`'s text for character offsets `[start, end)`; `spans` are in text order and do not overlap. */
export function textRanges(root: Node, spans: ReadonlyArray<readonly [number, number]>): Range[] {
  const ranges: Range[] = [];
  if (spans.length === 0) return ranges;
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  let offset = 0;
  let i = 0;
  let range: Range | null = null;
  for (let node = walker.nextNode() as Text | null; node && i < spans.length; node = walker.nextNode() as Text | null) {
    const length = node.data.length;
    // One text node can hold the end of a span and the start of the next.
    while (i < spans.length) {
      const [start, end] = spans[i];
      if (!range) {
        if (start >= offset + length) break;
        range = document.createRange();
        range.setStart(node, Math.max(0, start - offset));
      }
      if (end > offset + length) break;
      range.setEnd(node, end - offset);
      ranges.push(range);
      range = null;
      i += 1;
    }
    if (range && i < spans.length) range.setEnd(node, length);
    offset += length;
  }
  if (range) ranges.push(range);
  return ranges;
}

function textLength(root: Node): number {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  let length = 0;
  for (let node = walker.nextNode(); node; node = walker.nextNode()) length += (node as Text).data.length;
  return length;
}

const supported = () =>
  typeof CSS !== 'undefined' && 'highlights' in CSS && typeof Highlight !== 'undefined' &&
  !window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;

/**
 * While an answer streams, the characters each render adds blur in where they land (orbui's streaming text, 320ms):
 * CSS highlights over the drawn text, so no text node is split and the citation chips and markdown draw as ever.
 * One answer streams at a time, so the highlight names are the page's own.
 */
export function useStreamFade(box: RefObject<HTMLElement | null>, streaming: boolean): void {
  const state = useRef({ length: -1, arrivals: [] as Arrival[], frame: 0 });

  useLayoutEffect(() => {
    const root = box.current;
    const s = state.current;
    if (!root || !streaming || !supported()) {
      s.length = -1;
      return;
    }
    const length = textLength(root);
    if (s.length < 0) {
      // The first draw is what was there already (a reload, a remount): it does not come in again. Spans still fading
      // from an earlier stream measured another text.
      s.arrivals = [];
    } else if (length < s.length) {
      // The drawn text can get shorter (another text replaces it, markup closes). What is gone fades no more, so the
      // spans stay in text order without overlap, as `textRanges` needs them.
      s.arrivals = s.arrivals.filter((a) => a.start < length).map((a) => ({ ...a, end: Math.min(a.end, length) }));
    } else if (length > s.length) {
      s.arrivals.push({ start: s.length, end: length, at: performance.now() });
    }
    s.length = length;
    if (s.frame || s.arrivals.length === 0) return;
    addRules();
    const paint = (now: number) => {
      const el = box.current;
      s.arrivals = s.arrivals.filter((a) => now - a.at < STAGES[STAGES.length - 1].until);
      for (const stage of STAGES) CSS.highlights.delete(stage.name);
      if (!el || s.arrivals.length === 0) {
        s.frame = 0;
        return;
      }
      let from = 0;
      for (const stage of STAGES) {
        const spans = s.arrivals.filter((a) => now - a.at >= from && now - a.at < stage.until).map((a) => [a.start, a.end] as const);
        if (spans.length) CSS.highlights.set(stage.name, new Highlight(...textRanges(el, spans)));
        from = stage.until;
      }
      s.frame = requestAnimationFrame(paint);
    };
    s.frame = requestAnimationFrame(paint);
  });

  useLayoutEffect(
    () => () => {
      const s = state.current;
      cancelAnimationFrame(s.frame);
      s.frame = 0;
      if (typeof CSS !== 'undefined' && 'highlights' in CSS) for (const stage of STAGES) CSS.highlights.delete(stage.name);
    },
    [],
  );
}
