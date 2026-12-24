/**
 * Lets one part of the app hear about the messages that could not be sent: they go out with `fetch`, so the API client's
 * interceptors never see them. With no listener, which is the default, an announcement does nothing.
 */
export type StreamFailureListener = (error: unknown) => void;

const listeners = new Set<StreamFailureListener>();

/** Returns the function that stops listening. */
export function onStreamFailure(listener: StreamFailureListener): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

/** A listener that throws never breaks the failure being shown. */
export function announceStreamFailure(error: unknown): void {
  for (const listener of [...listeners]) {
    try {
      listener(error);
    } catch {
      // The chat is already showing a failure.
    }
  }
}
