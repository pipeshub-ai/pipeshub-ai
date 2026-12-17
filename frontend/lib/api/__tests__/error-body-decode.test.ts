/**
 * A failed download, preview or text call asks for `blob`, `arraybuffer` or
 * `text`, so its error body is not parsed for it. apiClient decodes it, so the
 * caller and the toast read the server's reason as on any other call.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { AxiosError, AxiosHeaders, type AxiosAdapter } from 'axios';
import { installMemoryStorage, jwtExpiringIn } from './sse-response';
import type { ProcessedError } from '../api-error';

installMemoryStorage();
installMemoryStorage('sessionStorage');

vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return { useAuthStore: auth.useAuthStore, logoutAndRedirect: vi.fn() };
});
vi.mock('@/lib/utils/jwt', () => ({ getUserIdFromToken: () => 'user-a' }));

const { useAuthStore } = await import('@/config');
const { apiClient } = await import('../axios-instance');
const { useToastStore } = await import('@/lib/store/toast-store');

const REASON = 'This file is still being indexed. Try again in a minute.';
const JSON_BODY = JSON.stringify({ error: { code: 'CONFLICT', message: REASON } });

function answerWith(status: number, data: unknown) {
  const adapter: AxiosAdapter = (config) =>
    Promise.reject(
      new AxiosError(`Request failed with status code ${status}`, 'ERR_BAD_REQUEST', config, null, {
        data,
        status,
        statusText: '',
        headers: new AxiosHeaders(),
        config,
      }),
    );
  apiClient.defaults.adapter = adapter;
}

async function failure(promise: Promise<unknown>): Promise<ProcessedError> {
  try {
    await promise;
  } catch (error) {
    return error as ProcessedError;
  }
  throw new Error('expected the call to fail');
}

beforeEach(() => {
  useAuthStore.setState({ accessToken: jwtExpiringIn(3600), isAuthenticated: true });
  useToastStore.setState({ toasts: [] });
  vi.spyOn(console, 'warn').mockImplementation(() => {});
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe('an error body that was not parsed for the caller', () => {
  it.each([
    ['text', JSON_BODY],
    ['arraybuffer', new TextEncoder().encode(JSON_BODY).buffer],
    ['arraybuffer (a byte view)', new TextEncoder().encode(JSON_BODY)],
    // jsdom's Blob has no text(); a browser's does.
    ['blob', Object.defineProperty(new Blob([JSON_BODY]), 'text', { value: async () => JSON_BODY })],
  ])('reads the reason from a %s body', async (_label, body) => {
    answerWith(409, body);
    const error = await failure(apiClient.get('/api/v1/document/x/download', { responseType: 'arraybuffer' }));
    expect(error.statusCode).toBe(409);
    expect(error.code).toBe('CONFLICT');
    expect(error.message).toBe(REASON);
  });

  it('keeps the status fallback for a body that is not JSON', async () => {
    answerWith(404, new TextEncoder().encode('%PDF-1.7 not json').buffer);
    const error = await failure(apiClient.get('/api/v1/document/x/download', { responseType: 'arraybuffer' }));
    expect(error.message).toBe('The requested resource was not found.');
  });

  it('keeps the status fallback for a text body that only looks like JSON', async () => {
    answerWith(409, '{ not json');
    const error = await failure(apiClient.get('/api/v1/x', { responseType: 'text' }));
    expect(error.message).toBe('A conflict occurred. Please try again.');
  });
});
