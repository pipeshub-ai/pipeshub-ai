import type { AxiosInstance } from 'axios';
import type { ProcessedError } from '@/lib/api/api-error';
import { extractApiErrorCode, extractApiErrorDetails } from '@/lib/api/api-error';
import { SETUP_KINDS, useSetupRequiredStore, type SetupKind } from '@/lib/store/setup-required-store';

export const SETUP_REQUIRED = 'SETUP_REQUIRED';

const kindsOf = (value: unknown): SetupKind[] =>
  Array.isArray(value) ? SETUP_KINDS.filter((k) => value.includes(k)) : [];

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

const refusalOf = (error: unknown): Record<string, unknown> | null => {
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
  return code === SETUP_REQUIRED ? (details ?? {}) : null;
};

/**
 * What the refused action needs, from a raw axios error, a ProcessedError or a
 * stream error (anything with `code` and `details`). Null when the error is not
 * a setup refusal or names nothing this app knows.
 */
export function missingSetupOf(error: unknown): SetupKind[] | null {
  const kinds = kindsOf(refusalOf(error)?.missing);
  return kinds.length ? kinds : null;
}

/** The kinds a refusal says this person cannot set. */
export const lockedSetupOf = (error: unknown): SetupKind[] => kindsOf(refusalOf(error)?.locked);

/** Opens the card for a refusal. False when `error` is not one. */
function showSetupRefusal(error: unknown): boolean {
  const missing = missingSetupOf(error);
  if (!missing) return false;
  useSetupRequiredStore.getState().show(missing, undefined, lockedSetupOf(error));
  return true;
}

// The settings saves that can satisfy a refusal.
const SAVES: ReadonlyArray<[string, readonly SetupKind[]]> = [
  ['/configurationManager/storageConfig', ['storage']],
  ['/configurationManager/smtpConfig', ['smtp']],
  ['/configurationManager/ai-models/providers', ['llm', 'embedding']],
];

/** Takes a card down once its setting is saved. Call it for every write that succeeded. */
export function noteSettingsSaved(url: string | undefined, body?: unknown): void {
  const saved = SAVES.find(([path]) => url?.includes(path));
  if (!saved) return;
  let kinds = saved[1];
  // Both model types are saved at one path: only the one actually sent is set up.
  if (kinds.includes('llm')) {
    const sent = typeof body === 'string' ? body : JSON.stringify(body ?? {});
    kinds = kinds.filter((k) => url?.includes(`/providers/${k}/`) || sent.includes(`"modelType":"${k}"`));
  }
  // Turning email off sets nothing up.
  if (kinds.includes('smtp') && /"enabled":\s*false/.test(typeof body === 'string' ? body : JSON.stringify(body ?? {}))) return;
  useSetupRequiredStore.getState().resolve(kinds);
}

/** Opens the card for a `fetch` response that was refused for missing setup; the API clients do this themselves. */
export async function watchSetupResponse(response: Response): Promise<void> {
  const body: unknown = await response
    .clone()
    .json()
    .catch(() => null);
  showSetupRefusal({ response: { data: body } });
}

const watched = new WeakSet<AxiosInstance>();

/**
 * A call the server refused for missing setup opens the setup card; each
 * client's `rejectShown` leaves its error toast out. Installed on every API client.
 */
export function watchSetupRequired(client: AxiosInstance): void {
  // Undefined while the client's module is still loading (vitest), or a stand-in without interceptors.
  if (!client?.interceptors || watched.has(client)) return;
  watched.add(client);
  client.interceptors.response.use((response) => {
    const method = response.config?.method;
    if (method && method !== 'get' && method !== 'delete') noteSettingsSaved(response.config.url, response.config.data);
    return response;
  }, (error: unknown) => {
    showSetupRefusal(error);
    return Promise.reject(error);
  });
}
