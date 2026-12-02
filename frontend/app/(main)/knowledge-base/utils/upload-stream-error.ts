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
  const text = [frame.message, nested].find((v): v is string => typeof v === 'string' && v.trim() !== '');
  return getUserFacingErrorMessage({ message: text ?? '' }, fallback);
}
