/**
 * The rows of a chat that carry `attribute`, in order. They are children of one element, so what is in them is not
 * searched: a long chat has tens of thousands of elements, and a scroll asks for its rows in every frame.
 */
export function rowsWith(scroller: Element, attribute: string): HTMLElement[] {
  const list = scroller.querySelector(`[${attribute}]`)?.parentElement;
  return list ? (Array.from(list.children) as HTMLElement[]).filter((row) => row.hasAttribute(attribute)) : [];
}

/** The answers' rows, each asked where its top is only when somebody reads it. */
export const answersIn = (scroller: Element): { key: string; readonly top: number }[] =>
  rowsWith(scroller, 'data-answer-id').map((row) => ({
    key: row.dataset.answerId ?? '',
    get top() {
      return row.getBoundingClientRect().top;
    },
  }));

/**
 * Of `count` rows, one under the other, the place of the last whose top is at or above `line`; -1 when none is. Looked
 * for from the end, where most readers are, in growing steps, then by halving: asking every row of a long chat for its
 * place, in every frame, slowed its scroll down.
 */
export function lastRowAbove(count: number, topOf: (at: number) => number, line: number): number {
  let above = count - 1;
  let below = count;
  for (let step = 1; above >= 0 && topOf(above) > line; step *= 2) {
    below = above;
    above = Math.max(-1, above - step);
  }
  while (below - above > 1) {
    const middle = (above + below) >> 1;
    if (topOf(middle) <= line) above = middle;
    else below = middle;
  }
  return above;
}
