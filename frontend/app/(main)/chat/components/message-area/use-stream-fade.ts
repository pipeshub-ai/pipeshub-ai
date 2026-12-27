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

const textLength = (root: Node): number => (root.textContent ?? '').length;

/**
 * Ranges over `root`'s text for character offsets `[start, end)`; `spans` are in text order and do not overlap. New text
 * stands at the end, so it is looked for from there: a frame costs what was added, not all the answer holds.
 */
export function textRanges(root: Node, spans: ReadonlyArray<readonly [number, number]>, length = textLength(root)): Range[] {
  const ranges: Range[] = [];
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  let node = walker.lastChild() as Text | null;
  /** Where `node` ends in the text. */
  let at = length;
  const back = () => {
    at -= node?.data.length ?? 0;
    node = walker.previousNode() as Text | null;
  };
  for (let i = spans.length - 1; i >= 0; i -= 1) {
    const [start, end] = spans[i];
    // Its text went again, as a correction takes some back: nothing is there to fade.
    if (start >= length) continue;
    while (node && at - node.data.length >= end) back();
    if (!node) break;
    const range = document.createRange();
    range.setEnd(node, Math.min(end, at) - at + node.data.length);
    while (node && at - node.data.length > start) back();
    if (!node) break;
    range.setStart(node, start - at + node.data.length);
    ranges.unshift(range);
  }
  return ranges;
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
      // Asked for before this one draws: if that fails, the next still clears it. The first stage is see-through.
      s.frame = requestAnimationFrame(paint);
      // Of the text as it is now: the last words still fade once the answer is done.
      const length = textLength(el);
      let from = 0;
      for (const stage of STAGES) {
        const spans = s.arrivals.filter((a) => now - a.at >= from && now - a.at < stage.until).map((a) => [a.start, a.end] as const);
        if (spans.length) CSS.highlights.set(stage.name, new Highlight(...textRanges(el, spans, length)));
        from = stage.until;
      }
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
