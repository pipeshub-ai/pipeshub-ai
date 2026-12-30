import { describe, expect, it } from 'vitest';
import { dateMode, dateWords, formatDay, andMore } from '../filter-words';
import { viewForChipField } from '../composer-filters-nav';

const t = ((key: string, o?: Record<string, unknown>) => `${key}${o ? JSON.stringify(o) : ''}`) as never;

describe('filter words', () => {
  it('formats a stored day as the locale writes it, as a UTC day, and falls back to the text for junk', () => {
    expect(formatDay('2026-12-03', 'en-US')).toBe('Dec 3, 2026');
    expect(formatDay('2026-12-03', 'en-GB')).toBe('3 Dec 2026');
    expect(formatDay('2026-12-03', 'en-US', false)).toBe('Dec 3');
    expect(formatDay('nope', 'en-US')).toBe('nope');
  });

  it('reads the four modes from the bounds', () => {
    expect(dateMode({ field: 'created', after: '2026-12-03', before: '2026-12-03' })).toBe('on');
    expect(dateMode({ field: 'created', after: '2026-12-03', before: '2026-12-04' })).toBe('between');
    expect(dateMode({ field: 'created', after: '2026-12-03' })).toBe('after');
    expect(dateMode({ field: 'created', before: '2026-12-03' })).toBe('before');
  });

  it('a range has no operator and says the year once when both days share it', () => {
    const w = dateWords({ field: 'modified', after: '2026-12-01', before: '2026-12-05' }, t, 'en-US');
    expect(w.op).toBe('');
    expect(w.value).toContain('"from":"Dec 1"');
    expect(w.value).toContain('"to":"Dec 5, 2026"');
  });

  it('says a first value and how many more only when there are more', () => {
    expect(andMore('Asha', 1, t)).toBe('Asha');
    expect(andMore('Asha', 3, t)).toContain('"count":2');
  });

  it('maps each chip field to the view it opens', () => {
    expect(['people', 'modifiers', 'date', 'others', 'tags'].map(viewForChipField)).toEqual(['author', 'editor', 'date', 'home', 'group:tags']);
  });
});
