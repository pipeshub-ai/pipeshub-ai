import { describe, it, expect } from 'vitest';
import { lastSyncedAt } from '../utils';

describe('lastSyncedAt', () => {
  it('is when the last sync run finished, not when the connector was last written', () => {
    expect(lastSyncedAt({ lastSyncFinishedAtTimestamp: 100, updatedAtTimestamp: 900 })).toBe(100);
  });

  it('is undefined until a run finishes, however recently the connector was written', () => {
    // A connector just created, or with sync just turned on, has only its last write: it has not synced.
    expect(lastSyncedAt({ updatedAtTimestamp: 900 })).toBeUndefined();
    expect(lastSyncedAt({ lastSyncFinishedAtTimestamp: null, updatedAtTimestamp: 900 })).toBeUndefined();
  });

  it('is undefined for a connector that never synced', () => {
    expect(lastSyncedAt({})).toBeUndefined();
  });
});
