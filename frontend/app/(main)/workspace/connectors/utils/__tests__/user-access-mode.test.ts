import { describe, it, expect } from 'vitest';
import { isPerUserAccess } from '../user-access-mode';
import type { ConnectorConfig } from '../../types';

const withSync = (sync: unknown): ConnectorConfig => ({ config: { auth: {}, sync, filters: {} } }) as unknown as ConnectorConfig;

describe('isPerUserAccess (mirrors the connectors service access_mode)', () => {
  it('is false with no config, no sync or no accessMode (workspace mode)', () => {
    expect(isPerUserAccess(undefined)).toBe(false);
    expect(isPerUserAccess(null)).toBe(false);
    expect(isPerUserAccess({ config: {} } as unknown as ConnectorConfig)).toBe(false);
    expect(isPerUserAccess(withSync({}))).toBe(false);
    expect(isPerUserAccess(withSync({ values: {}, customValues: { other: 'x' } }))).toBe(false);
  });

  it('reads accessMode flat, from values, or from customValues', () => {
    expect(isPerUserAccess(withSync({ accessMode: 'per_user' }))).toBe(true);
    expect(isPerUserAccess(withSync({ values: { accessMode: 'per_user' } }))).toBe(true);
    expect(isPerUserAccess(withSync({ customValues: { accessMode: 'per_user' } }))).toBe(true);
    expect(isPerUserAccess(withSync({ customValues: { accessMode: 'workspace' } }))).toBe(false);
  });

  it('takes the first accessMode set, in the order sync, values, customValues', () => {
    expect(isPerUserAccess(withSync({ accessMode: 'workspace', customValues: { accessMode: 'per_user' } }))).toBe(false);
    expect(isPerUserAccess(withSync({ accessMode: '', values: { accessMode: 'per_user' } }))).toBe(true);
    expect(isPerUserAccess(withSync({ values: { accessMode: 'workspace' }, customValues: { accessMode: 'per_user' } }))).toBe(false);
  });
});
