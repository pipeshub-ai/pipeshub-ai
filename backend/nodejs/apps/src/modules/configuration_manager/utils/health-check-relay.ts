import { handleBackendError } from '../../../libs/errors/backend-error';
import { AIServiceResponse } from '../constants/constants';

/**
 * The error for a 503 the AI service sent before any health check ran: its sign-in or admin check could
 * not get the caller's role from this API, so the body is FastAPI's `{detail}`, not a check's own
 * `{status, ...}`. Relayed as every other call to it is: the 503, the sentence when it is one we wrote,
 * and Retry-After. Any other answer (a check's own body, a proxy page) is left to the caller.
 */
export const unavailableBeforeCheck = (
  response: AIServiceResponse | undefined,
  operation: string,
): Error | undefined =>
  response?.statusCode === 503 &&
  typeof (response.data as { detail?: unknown } | null | undefined)?.detail ===
    'string'
    ? handleBackendError(response, operation)
    : undefined;
