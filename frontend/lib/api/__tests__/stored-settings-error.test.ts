import { describe, expect, it } from 'vitest';
import { getStoredSettingsErrorKind, isStoreUnavailableError, storedSettingsErrorMessageKey } from '../stored-settings-error';

const failure = (status: number, data: unknown) => ({ response: { status, data } });

describe('getStoredSettingsErrorKind', () => {
  it('recognises the Node error body for an unreadable stored setting', () => {
    expect(getStoredSettingsErrorKind(failure(503, { error: { code: 'CONFIG_UNREADABLE', message: 'x' } }))).toBe('unreadable');
  });

  it('recognises the Python body passed through directly', () => {
    expect(getStoredSettingsErrorKind(failure(503, { detail: { code: 'CONFIG_UNREADABLE' } }))).toBe('unreadable');
  });

  it('recognises a lost race', () => {
    expect(getStoredSettingsErrorKind(failure(409, { error: { code: 'CONFIG_CONFLICT' } }))).toBe('conflict');
  });

  it('recognises the apiClient processed error, which keeps the response on originalError', () => {
    const processed = {
      type: 'SERVER_ERROR',
      message: 'x',
      statusCode: 503,
      originalError: { response: { data: { error: { code: 'CONFIG_UNREADABLE' } } } },
    };
    expect(getStoredSettingsErrorKind(processed)).toBe('unreadable');
    expect(
      getStoredSettingsErrorKind({ ...processed, statusCode: 409, originalError: { response: { data: { error: { code: 'CONFIG_CONFLICT' } } } } }),
    ).toBe('conflict');
  });

  it('is null for every other error, so a page keeps its ordinary handling', () => {
    expect(getStoredSettingsErrorKind(failure(503, { error: { code: 'INTERNAL_ERROR' } }))).toBeNull();
    expect(getStoredSettingsErrorKind(failure(409, { error: { code: 'DUPLICATE' } }))).toBeNull();
    expect(getStoredSettingsErrorKind(new Error('boom'))).toBeNull();
    expect(getStoredSettingsErrorKind(undefined)).toBeNull();
  });
});

describe('storedSettingsErrorMessageKey', () => {
  it('names the message for each kind and nothing for other errors', () => {
    expect(storedSettingsErrorMessageKey(failure(503, { error: { code: 'CONFIG_UNREADABLE' } }))).toBe('storedSettings.unreadable');
    expect(storedSettingsErrorMessageKey(failure(409, { error: { code: 'CONFIG_CONFLICT' } }))).toBe('storedSettings.conflict');
    expect(storedSettingsErrorMessageKey(failure(500, { error: { code: 'INTERNAL_ERROR' } }))).toBeNull();
  });
});

describe('isStoreUnavailableError', () => {
  it('is a 503 that is not an unreadable stored value (the store cannot be reached)', () => {
    expect(isStoreUnavailableError(failure(503, { detail: 'The settings store could not be reached.' }))).toBe(true);
    expect(isStoreUnavailableError({ statusCode: 503, originalError: { response: { status: 503, data: {} } } })).toBe(true);
    expect(isStoreUnavailableError(failure(503, { error: { code: 'CONFIG_STORE_UNAVAILABLE' } }))).toBe(true);
  });

  it('is not an unreadable value, a conflict, a 403 or any other failure', () => {
    expect(isStoreUnavailableError(failure(503, { error: { code: 'CONFIG_UNREADABLE' } }))).toBe(false);
    expect(isStoreUnavailableError(failure(403, { detail: 'MCP servers are disabled for this organization.' }))).toBe(false);
    expect(isStoreUnavailableError(failure(500, {}))).toBe(false);
    expect(isStoreUnavailableError(new Error('boom'))).toBe(false);
  });
});
