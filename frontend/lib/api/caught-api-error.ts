import { extractApiErrorCode, getUserFacingErrorMessage, isProcessedError } from './api-error';

/**
 * Reading a caught API failure the same way whichever client threw it.
 *
 * `apiClient` rejects with a `ProcessedError`, a plain object that keeps the
 * AxiosError on `originalError`. `publicAuthClient` rejects with the AxiosError
 * itself, because its callers (and the enterprise build's) read
 * `response.status` and `response.data` directly. Code that reads either kind
 * through these helpers gets the server's body, status and code from both.
 */

type ResponseLike = { response?: { status?: unknown; data?: unknown } };

/** The AxiosError behind a caught value: the `originalError` of a `ProcessedError`, else the value itself. */
export function unwrapApiError(err: unknown): unknown {
  return isProcessedError(err) && err.originalError ? err.originalError : err;
}

/** The parsed response body of a failed request, when one came back. */
export function apiErrorBody(err: unknown): unknown {
  return (unwrapApiError(err) as ResponseLike | null | undefined)?.response?.data;
}

/** The HTTP status of a failed request; undefined when no answer came (network, timeout). */
export function apiErrorStatus(err: unknown): number | undefined {
  if (isProcessedError(err) && typeof err.statusCode === 'number') return err.statusCode;
  const status = (unwrapApiError(err) as ResponseLike | null | undefined)?.response?.status;
  return typeof status === 'number' ? status : undefined;
}

/** The machine-readable `error.code` the server sent (e.g. `HTTP_SLACK_LINK_OTHER_ORG`). */
export function apiErrorCode(err: unknown): string | undefined {
  if (isProcessedError(err) && err.code) return err.code;
  return extractApiErrorCode(apiErrorBody(err));
}

/**
 * The message for a refused OAuth-style request: the server's
 * `error_description` (`error` there is a code such as `invalid_grant`, not a
 * sentence), else whatever `getUserFacingErrorMessage` finds, else `fallback`.
 */
export function oauthErrorMessage(err: unknown, fallback: string): string {
  const body = apiErrorBody(err);
  const description =
    body && typeof body === 'object' ? (body as { error_description?: unknown }).error_description : undefined;
  if (typeof description === 'string' && description.trim()) return description.trim();
  return getUserFacingErrorMessage(err, fallback);
}
