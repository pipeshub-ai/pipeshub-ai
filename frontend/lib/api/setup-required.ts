import type { AxiosInstance } from 'axios';
import type { ProcessedError } from '@/lib/api/api-error';
import { extractApiErrorCode, extractApiErrorDetails } from '@/lib/api/api-error';
import { SETUP_KINDS, useSetupRequiredStore, type SetupKind } from '@/lib/store/setup-required-store';

export const SETUP_REQUIRED = 'SETUP_REQUIRED';

const kindsOf = (details: Record<string, unknown> | undefined): SetupKind[] => {
  const missing = details?.missing;
  return Array.isArray(missing) ? SETUP_KINDS.filter((k) => missing.includes(k)) : [];
};

// Binary requests get the JSON error body as bytes, and the toast decision is synchronous.
const bodyOf = (data: unknown): unknown => {
  const bytes = ArrayBuffer.isView(data) || Object.prototype.toString.call(data) === '[object ArrayBuffer]';
  if (!bytes) return data;
  try {
    return JSON.parse(new TextDecoder().decode(data as ArrayBuffer));
  } catch {
    return undefined;
  }
};

/**
 * What the refused action needs, from a raw axios error, a ProcessedError or a
 * stream error (anything with `code` and `details`). Null when the error is not
 * a setup refusal or names nothing this app knows.
 */
export function missingSetupOf(error: unknown): SetupKind[] | null {
  if (!error || typeof error !== 'object') return null;
  const e = error as Partial<ProcessedError> & { response?: { data?: unknown } };
  let code = e.code;
  let details = e.details;
  const raw = (e.originalError as { response?: { data?: unknown } } | undefined)?.response ?? e.response;
  if (raw && code !== SETUP_REQUIRED) {
    const body = bodyOf(raw.data);
    code = extractApiErrorCode(body);
    details = extractApiErrorDetails(body);
  }
  if (code !== SETUP_REQUIRED) return null;
  const kinds = kindsOf(details);
  return kinds.length ? kinds : null;
}

const watched = new WeakSet<AxiosInstance>();

/**
 * A call the server refused for missing setup opens the setup card instead of
 * an error toast. Installed on every API client.
 */
export function watchSetupRequired(client: AxiosInstance): void {
  // Undefined while the client's module is still loading (vitest), or a stand-in without interceptors.
  if (!client?.interceptors || watched.has(client)) return;
  watched.add(client);
  client.interceptors.request.use((config) => {
    const caller = config.suppressErrorToast;
    config.suppressErrorToast = (error: ProcessedError) =>
      missingSetupOf(error) !== null || (typeof caller === 'function' ? caller(error) : caller === true);
    return config;
  });
  client.interceptors.response.use(undefined, (error: unknown) => {
    const missing = missingSetupOf(error);
    if (missing) useSetupRequiredStore.getState().show(missing, null);
    return Promise.reject(error);
  });
}
