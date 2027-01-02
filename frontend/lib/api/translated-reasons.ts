/**
 * The server's sentences an app build says in the reader's own language, by reason code. It imports nothing, so
 * registering one does not set up the translations before the build's own strings are in place.
 */
export const translatedReasons = new Map<string, string>();

/** Says the server's sentence with this reason code in the reader's language, from the given locale key. */
export function translateReason(reasonCode: string, key: string): void {
  translatedReasons.set(reasonCode, key);
}
