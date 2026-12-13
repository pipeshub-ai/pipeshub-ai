/** A `ProcessedError` exactly as `apiClient` rejects with it, for tests that mock a page's api module. */
import { AxiosError, AxiosHeaders, type InternalAxiosRequestConfig } from 'axios';
import { processError, type ProcessedError } from '../api-error';

export function serverRefusal(status: number, data: unknown): ProcessedError {
  const config = { headers: new AxiosHeaders() } as InternalAxiosRequestConfig;
  const response = { data, status, statusText: '', headers: new AxiosHeaders(), config };
  return processError(new AxiosError(`Request failed with status code ${status}`, 'ERR_BAD_REQUEST', config, null, response));
}

/** The Node error middleware's body: `{ error: { code, message, requestId } }`. */
export const nodeError = (code: string, message: string, requestId?: string) => ({
  error: { code, message, ...(requestId ? { requestId } : {}) },
});
