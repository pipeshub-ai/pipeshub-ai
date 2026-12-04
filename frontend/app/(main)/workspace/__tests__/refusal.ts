import { AxiosError, type AxiosResponse, type InternalAxiosRequestConfig } from 'axios';
import { processError, type ProcessedError } from '@/lib/api/api-error';

/**
 * The `ProcessedError` the real `apiClient` rejects with when the Node API
 * refuses a call with its error envelope `{ error: { code, message, requestId } }`.
 */
export function refusal(status: number, message: string, requestId = 'req-e9e'): ProcessedError {
  const data = { error: { code: 'HTTP_REFUSED', message, requestId } };
  return processError(
    new AxiosError(
      `Request failed with status code ${status}`,
      status >= 500 ? 'ERR_BAD_RESPONSE' : 'ERR_BAD_REQUEST',
      { headers: {} } as InternalAxiosRequestConfig,
      {},
      { status, data, statusText: '', headers: {}, config: {} } as AxiosResponse,
    ),
  );
}
