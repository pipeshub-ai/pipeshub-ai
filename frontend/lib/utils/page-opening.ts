import { useSyncExternalStore } from 'react';

/**
 * What the app reads ahead of a menu nobody has opened yet waits until the page has opened. A page asks for a great deal
 * in its first seconds, and people open the app together (a morning, a notice to everyone): what the first screen does
 * not show then stands in the way of what it does, everybody's. It is read `afterMs` and up to `spreadMs` more after the
 * reads that fill that screen are back (`forFirstScreen`), or at once when the person turns to it: a press or a key
 * anywhere, or the pointer over the message box, where those menus are. Not a press on a link: the chat it opens fills
 * the screen next, and on a slow line these reads would hold it up. A read that hangs holds it up for `atMostMs`.
 * Tests may set it.
 */
export const PAGE_OPENING = { afterMs: 3_000, spreadMs: 5_000, atMostMs: 30_000 };

/** Marks the message box and its toolbar (`chat-input.tsx`). */
const MESSAGE_BOX = '[data-composer-shell]';

let opening = false;
let timer: ReturnType<typeof setTimeout> | null = null;
const waiting = new Set<() => void>();
/** The reads of the first screen that are out. */
const filling = new Set<Promise<unknown>>();

const onPointerOver = (event: Event) => {
  if (event.target instanceof Element && event.target.closest(MESSAGE_BOX)) settle();
};

const onPress = (event: Event) => {
  const pressed = event.target instanceof Element ? event.target.closest('a[href], button, [role="button"]') : null;
  if (pressed?.matches('a[href]')) count();
  else settle();
};

function listen(on: boolean): void {
  const change = on ? document.addEventListener : document.removeEventListener;
  change.call(document, 'pointerdown', onPress, true);
  change.call(document, 'keydown', settle, true);
  change.call(document, 'pointerover', onPointerOver, true);
}

function count(): void {
  if (timer !== null) clearTimeout(timer);
  const { afterMs, spreadMs, atMostMs } = PAGE_OPENING;
  timer = waiting.size === 0 ? null : setTimeout(settle, filling.size > 0 ? atMostMs : afterMs + Math.random() * spreadMs);
}

function settle(): void {
  if (!opening) return;
  opening = false;
  listen(false);
  if (timer !== null) clearTimeout(timer);
  timer = null;
  filling.clear();
  const works = [...waiting];
  waiting.clear();
  for (const work of works) work();
}

/** The app's layout is loading: until the page has settled, `whenPageSettled` waits. Without it nothing ever does. */
export function pageOpens(): void {
  if (opening || typeof document === 'undefined') return;
  opening = true;
  listen(true);
}

/** A read that fills the first screen: what waits for the page waits for it too, as long as a busy server takes. */
export function forFirstScreen<T>(read: Promise<T>): Promise<T> {
  if (!opening) return read;
  filling.add(read);
  count();
  const done = () => {
    if (filling.delete(read)) count();
  };
  read.then(done, done);
  return read;
}

/** Runs `work` once the page has settled, at once when it has. Returns the call that lets it go. */
export function whenPageSettled(work: () => void): () => void {
  if (!opening) {
    work();
    return () => undefined;
  }
  waiting.add(work);
  if (timer === null) count();
  return () => {
    waiting.delete(work);
  };
}

/** Whether the page has settled, for a read a hook makes. */
export function usePageSettled(): boolean {
  return useSyncExternalStore(
    whenPageSettled,
    () => !opening,
    () => false,
  );
}
