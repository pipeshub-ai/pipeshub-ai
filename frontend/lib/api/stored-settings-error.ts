/**
 * The API answers 503 CONFIG_UNREADABLE when a stored setting is there but cannot be read (usually a SECRET_KEY that
 * is not the one the data was written with), and 409 CONFIG_CONFLICT when someone else changed it between the read and the
 * save. A page must say so, and must not treat an unreadable value as "not configured" or offer a save that would
 * replace it.
 */
export type StoredSettingsErrorKind = 'unreadable' | 'conflict';

export const STORED_SETTINGS_UNREADABLE_KEY = 'storedSettings.unreadable';
export const STORED_SETTINGS_CONFLICT_KEY = 'storedSettings.conflict';

interface MaybeApiError {
  response?: { status?: number; data?: unknown };
  /** The apiClient's processed error keeps the axios error here. */
  originalError?: { response?: { status?: number; data?: unknown } };
  statusCode?: number;
  details?: unknown;
}

const codeOf = (data: unknown): string | undefined => {
  if (typeof data !== 'object' || data === null) return undefined;
  const body = data as { error?: unknown; detail?: unknown; code?: unknown };
  for (const nested of [body.error, body.detail, body]) {
    if (typeof nested === 'object' && nested !== null) {
      const code = (nested as { code?: unknown }).code;
      if (typeof code === 'string') return code;
    }
  }
  return typeof body.code === 'string' ? body.code : undefined;
};

/** Which of the two cases an error from the API is, or null for any other error. */
export function getStoredSettingsErrorKind(error: unknown): StoredSettingsErrorKind | null {
  const err = error as MaybeApiError | null | undefined;
  const code =
    codeOf(err?.response?.data) ?? codeOf(err?.originalError?.response?.data) ?? codeOf(err?.details);
  if (code === 'CONFIG_UNREADABLE') return 'unreadable';
  if (code === 'CONFIG_CONFLICT') return 'conflict';
  return null;
}

// The errors a screen has taken to show in place, and the screens that show every such error in place.
const claimed = new WeakSet<object>();
let inlineSurfaces = 0;

/**
 * Like getStoredSettingsErrorKind, for a caller that shows the error itself: the global error toast, which waits one
 * tick for this, then does not repeat it.
 */
export function claimStoredSettingsError(error: unknown): StoredSettingsErrorKind | null {
  const kind = getStoredSettingsErrorKind(error);
  if (kind && typeof error === 'object' && error !== null) claimed.add(error);
  return kind;
}

/**
 * For a screen whose reads reach it too late to claim (SWR): while registered, every such error counts as shown in
 * place. Returns the unregister function.
 */
export function registerStoredSettingsSurface(): () => void {
  inlineSurfaces += 1;
  return () => {
    inlineSurfaces -= 1;
  };
}

/** Whether a screen already shows this error in place, so a toast would only repeat it. */
export const isStoredSettingsErrorShownInline = (error: unknown): boolean =>
  getStoredSettingsErrorKind(error) !== null &&
  (inlineSurfaces > 0 || (typeof error === 'object' && error !== null && claimed.has(error)));

/** The i18n key of the message for an error kind. */
export const storedSettingsMessageKey = (kind: StoredSettingsErrorKind): string =>
  kind === 'unreadable' ? STORED_SETTINGS_UNREADABLE_KEY : STORED_SETTINGS_CONFLICT_KEY;

/** The i18n key of the message for an API error, or null when the error is not about stored settings. The caller shows it. */
export function storedSettingsErrorMessageKey(error: unknown): string | null {
  const kind = claimStoredSettingsError(error);
  return kind ? storedSettingsMessageKey(kind) : null;
}

/**
 * A 503 that is not an unreadable stored value: the settings store (or the service in front of it) could not be
 * reached. A page must say it is unavailable, not that a feature is "disabled" or a list is empty.
 */
export function isStoreUnavailableError(error: unknown): boolean {
  const err = error as MaybeApiError | null | undefined;
  const status = err?.statusCode ?? err?.response?.status ?? err?.originalError?.response?.status;
  if (status !== 503) return false;
  return getStoredSettingsErrorKind(error) === null;
}
