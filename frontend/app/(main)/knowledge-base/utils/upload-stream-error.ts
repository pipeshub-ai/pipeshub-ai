import { getUserFacingErrorMessage } from '@/lib/api/api-error';

/**
 * Why an upload stream's `error` frame failed the batch, for the rows it fails. The Node route
 * sends `{ message }`; a frame relayed from another service may carry `{ error: "…" }` or
 * `{ error: { message } }` instead. Text that reads as code or a stack trace gives `fallback`.
 */
export function uploadStreamErrorMessage(data: unknown, fallback: string): string {
  const frame = (data && typeof data === 'object' ? data : {}) as { message?: unknown; error?: unknown };
  const nested =
    frame.error && typeof frame.error === 'object' ? (frame.error as { message?: unknown }).message : frame.error;
  // The first one written for a reader: a technical top-level `message` gives way to a readable nested one.
  for (const text of [frame.message, nested]) {
    if (typeof text !== 'string') continue;
    const readable = getUserFacingErrorMessage({ message: text }, '');
    if (readable) return readable;
  }
  return fallback;
}
