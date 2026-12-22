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
let lastPrimitive: { value: unknown; at: number } | null = null;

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
    const at = Date.now();
    if (lastPrimitive && Object.is(lastPrimitive.value, error) && at - lastPrimitive.at < SAME_FAILURE_MS) return;
    lastPrimitive = { value: error, at };
  }
  for (const listener of [...listeners]) {
    try {
      listener(error);
    } catch {
      // The page is already showing a failure.
    }
  }
}
