// What the explorer imports from '@/lib/api': a client whose requests go to the in-browser fake backend.
import { handle } from '../fake-graph-server';

export { ErrorType, fieldErrorsOf, isProcessedError } from '@/lib/api/api-error';
export type { ProcessedError } from '@/lib/api/api-error';
export { toastApiFailure } from '@/lib/api/error-toast';

export const apiClient = {
  async get<T>(url: string, _config?: unknown): Promise<{ data: T }> {
    return { data: (await handle(url, undefined)) as T };
  },
  async post<T>(url: string, body: unknown, _config?: unknown): Promise<{ data: T }> {
    return { data: (await handle(url, body)) as T };
  },
};
export const sharedGet = async <T>(url: string): Promise<T> => (await apiClient.get<T>(url)).data;

// The rest of the app streams chats; the explorer does not.
const noStream = (): never => {
  throw new Error('The harness has no streams');
};
export const streamSSERequest = noStream;
export const streamSSEGet = noStream;
