import { AxiosError, AxiosHeaders } from 'axios';
import { processError, type ProcessedError } from '../api-error';

/**
 * What `publicAuthClient` rejects with when the server answered: axios's own
 * AxiosError, whose `message` is "Request failed with status code <n>".
 */
export function serverRefusal(status: number, data?: unknown, headers: Record<string, string> = {}): AxiosError {
  const config = { headers: new AxiosHeaders() };
  return new AxiosError(
    `Request failed with status code ${status}`,
    status >= 500 ? 'ERR_BAD_RESPONSE' : 'ERR_BAD_REQUEST',
    config,
    {},
    { status, statusText: '', headers, config, data },
  );
}

/** What `publicAuthClient` rejects with when no answer came. */
export function networkFailure(): AxiosError {
  return new AxiosError('Network Error', 'ERR_NETWORK', { headers: new AxiosHeaders() }, {});
}

/** What `apiClient` rejects with for the same answer: the processed error, the AxiosError on `originalError`. */
export function processedRefusal(status: number, data?: unknown): ProcessedError {
  return processError(serverRefusal(status, data) as AxiosError<never>);
}
