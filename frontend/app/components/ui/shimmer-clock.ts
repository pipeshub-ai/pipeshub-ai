/**
 * One clock for every loading pulse, and one wave down the page. A CSS animation counts from the
 * moment its element mounts, so skeletons that appear a beat apart would pulse out of step, and
 * each skeleton staggered its bars its own way. Each `shimmer-pulse` is moved onto the page's
 * timeline at an offset set by how far down the page it sits: bars on one line pulse together and
 * the pulse runs top to bottom, the same in a table, a settings page or a sidebar. Any delay a
 * skeleton set itself is dropped, so it cannot fight the wave.
 *
 * A skeleton is put on the clock as soon as it enters the page, before the browser draws it, so its
 * first frame is already in the wave (waiting for the pulse to start showed one frame in CSS timing,
 * then a jump). The `animationstart` listener catches anything that starts pulsing later, such as an
 * element that gains the class. Imported for its side effect, once per page.
 */

/** How far behind the bar above a bar runs: a 60px table row trails the one above it by 80ms. */
export const SHIMMER_WAVE_MS_PER_PX = 80 / 60;

const SHIMMER = '.skeleton-shimmer, [style*="shimmer-pulse"]';
// Each pulse is placed once: re-placing one that has moved (a list scrolling) would make it jump
const placed = new WeakSet<Animation>();

/** Puts an element's pulse on the page clock by its height on the page. */
export function placeShimmer(el: Element): void {
  if (typeof el.getAnimations !== 'function') return; // test DOMs have no animations
  const pulses = el.getAnimations().filter((a) => (a as CSSAnimation).animationName === 'shimmer-pulse' && !placed.has(a));
  if (pulses.length === 0) return;
  const top = el.getBoundingClientRect().top;
  for (const animation of pulses) {
    animation.effect?.updateTiming({ delay: 0 });
    animation.startTime = Math.max(0, top) * SHIMMER_WAVE_MS_PER_PX;
    placed.add(animation);
  }
}

export function syncShimmer(e: AnimationEvent): void {
  if (e.animationName !== 'shimmer-pulse' || !(e.target instanceof Element)) return;
  placeShimmer(e.target);
}

/** Places every pulse in the nodes just added; runs before the browser draws them. */
export function placeAdded(records: MutationRecord[]): void {
  for (const record of records) {
    for (const node of Array.from(record.addedNodes)) {
      if (!(node instanceof Element)) continue;
      if (node.matches(SHIMMER)) placeShimmer(node);
      node.querySelectorAll(SHIMMER).forEach(placeShimmer);
    }
  }
}

if (typeof document !== 'undefined') {
  document.addEventListener('animationstart', syncShimmer, true);
  if (typeof MutationObserver !== 'undefined') {
    new MutationObserver(placeAdded).observe(document.documentElement, { childList: true, subtree: true });
  }
}
