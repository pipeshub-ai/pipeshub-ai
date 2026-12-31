import { useLayoutEffect, useRef, useState, type ReactNode, type RefObject } from 'react';
import { createPortal } from 'react-dom';

interface Home {
  /** Holds the node's elements, wherever they stand. */
  readonly host: HTMLElement;
  /** Where it waits between two places: unseen, but still on the page. */
  readonly parking: RefObject<HTMLDivElement | null>;
  giveBackFocus: (() => void) | null;
}

/** Puts `node` into `parent`: whole where the browser can, so that it never loses the focus. */
function moveInto(parent: HTMLElement, node: HTMLElement): void {
  const target = parent as HTMLElement & { moveBefore?(node: Node, child: Node | null): void };
  if (target.moveBefore && parent.isConnected && node.isConnected) target.moveBefore(node, null);
  else parent.appendChild(node);
}

/** Notes what a browser drops when it takes `within` off the page: the focus, the caret, how far the field is scrolled. */
function holdFocus(within: HTMLElement): (() => void) | null {
  const focused = document.activeElement;
  if (!(focused instanceof HTMLElement) || !within.contains(focused)) return null;
  const field = focused instanceof HTMLTextAreaElement || focused instanceof HTMLInputElement ? focused : null;
  const [start, end, direction] = field ? [field.selectionStart, field.selectionEnd, field.selectionDirection] : [];
  const { anchorNode, anchorOffset = 0, focusNode, focusOffset = 0 } = document.getSelection() ?? {};
  const scrolled: Array<{ el: Element; top: number }> = [];
  for (let el: Element | null = focused; el && el !== within; el = el.parentElement) {
    if (el.scrollTop > 0) scrolled.push({ el, top: el.scrollTop });
  }
  return () => {
    const now = document.activeElement;
    // Gone elsewhere meanwhile: it stays there.
    if (now !== focused && now !== null && now !== document.body) return;
    if (now !== focused) {
      focused.focus({ preventScroll: true });
      if (typeof start === 'number' && typeof end === 'number') field?.setSelectionRange(start, end, direction ?? undefined);
    }
    // Rich text loses its caret even where the focus stays: a field's belongs to the field, this one to the page.
    if (!field && anchorNode && focusNode && focused.contains(anchorNode) && focused.contains(focusNode)) {
      document.getSelection()?.setBaseAndExtent(anchorNode, anchorOffset, focusNode, focusOffset);
    }
    scrolled.forEach(({ el, top }) => {
      el.scrollTop = top;
    });
  };
}

function Place({ home }: { home: Home }) {
  const spotRef = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const spot = spotRef.current;
    if (!spot) return undefined;
    moveInto(spot, home.host);
    home.giveBackFocus?.();
    home.giveBackFocus = null;
    return () => {
      // The next place may have it already.
      if (home.host.parentNode !== spot) return;
      home.giveBackFocus = holdFocus(home.host);
      if (home.parking.current) moveInto(home.parking.current, home.host);
    };
  }, [home]);
  return <div ref={spotRef} style={{ display: 'contents' }} />;
}

/**
 * A node the page shows now here, now there. React throws a node away and draws a new one when its parent changes: a box
 * someone is typing in then loses its focus and the letters typed until it has it again. Put `place` wherever the node
 * is to stand, one at a time, and render `node` once, after the places, in what outlives them all. A move is one step,
 * with no key press in between.
 */
export function useMovableNode(children: ReactNode): { place: ReactNode; node: ReactNode } {
  const parking = useRef<HTMLDivElement>(null);
  const [home] = useState<Home | null>(() => {
    if (typeof document === 'undefined') return null;
    const host = document.createElement('div');
    host.style.display = 'contents';
    return { host, parking, giveBackFocus: null };
  });
  if (!home) return { place: children, node: null };
  return {
    place: <Place home={home} />,
    node: (
      <>
        <div ref={parking} hidden />
        {createPortal(children, home.host)}
      </>
    ),
  };
}
