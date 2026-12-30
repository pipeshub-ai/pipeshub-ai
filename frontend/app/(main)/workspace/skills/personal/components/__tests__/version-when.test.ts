import { describe, expect, it } from 'vitest';
import { versionWhen } from '../skill-editor-panel';

describe('versionWhen', () => {
  it('reads seconds, milliseconds and ISO strings as the same moment', () => {
    const iso = '2026-12-01T10:00:00Z';
    const ms = Date.parse(iso);
    expect(versionWhen(ms)).toBe(versionWhen(iso));
    expect(versionWhen(ms / 1000)).toBe(versionWhen(iso));
    // The server sends the milliseconds as text.
    expect(versionWhen(String(ms))).toBe(versionWhen(iso));
    expect(versionWhen(iso)).not.toBe('');
  });

  it('says nothing for a missing or broken date', () => {
    expect(versionWhen(null)).toBe('');
    expect(versionWhen('')).toBe('');
    expect(versionWhen('not a date')).toBe('');
  });
});
