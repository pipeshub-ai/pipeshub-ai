/**
 * Lets one part of the app hear about the errors that error boundaries catch: the browser gives those no `error` event.
 * With no listener, which is the default, an announcement does nothing.
 */
export type RenderErrorListener = (error: unknown) => void;

const listeners = new Set<RenderErrorListener>();
// A boundary and the fallback it shows both see the same error.
const announced = new WeakSet<object>();
// A thrown string or number has no identity: the same value again this soon is the same failure.
const SAME_FAILURE_MS = 1_000;
const recentPrimitives = new Map<unknown, number>();

/** Returns the function that stops listening. */
export function onRenderError(listener: RenderErrorListener): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

/** Announces an error once, however many places see it. A listener that throws never breaks the fallback being shown. */
export function announceRenderError(error: unknown): void {
  if (listeners.size === 0) return;
  if (typeof error === 'object' && error !== null) {
    if (announced.has(error)) return;
    announced.add(error);
  } else {
    const now = Date.now();
    for (const [value, at] of recentPrimitives) if (now - at >= SAME_FAILURE_MS) recentPrimitives.delete(value);
    if (recentPrimitives.has(error)) return;
    recentPrimitives.set(error, now);
  }
  for (const listener of [...listeners]) {
    try {
      listener(error);
    } catch {
      // The page is already showing a failure.
    }
  }
}
