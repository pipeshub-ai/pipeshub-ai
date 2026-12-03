import { isProcessedError } from '@/lib/api/api-error';
import { describeFailure, isUntoldFailure } from '@/lib/api/error-description';

/**
 * The server's reason for a failed call, as a sentence with the reference an admin can find it by,
 * for a row or line that says what failed. Undefined when there is nothing a reader should see: not
 * an API failure (our own code's error), no reason, text that reads as code, a cancelled request or
 * a sign-out.
 */
export function failureReason(error: unknown): string | undefined {
  if (!isProcessedError(error) || isUntoldFailure(error)) return undefined;
  return describeFailure(error) || undefined;
}

/** A line that says what failed, followed by the server's reason when there is one. */
export function withReason(text: string, reason: string | undefined): string {
  return reason ? `${text} ${reason}` : text;
}
