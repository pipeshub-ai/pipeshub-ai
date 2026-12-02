import { describeFailure } from '@/lib/api/error-description';

/**
 * The inline text for something that failed to load: our sentence saying what
 * failed, then the server's reason when it was written for a reader, and the
 * reference an admin can find it by. Technical text never shows; then only
 * `generic` does.
 */
export function loadFailureText(generic: string, error: unknown): string {
  const detail = describeFailure(error);
  return detail ? `${generic} ${detail}` : generic;
}
