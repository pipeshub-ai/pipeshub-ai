import { afterEach, describe, expect, it } from 'vitest';
import { i18n } from '@/lib/i18n';
import type { FilterSchemaField } from '../../types';
import { collectSyncFilterErrors } from '../sync-filter-save-guards';

const space = { name: 'space', displayName: 'Space', fieldType: 'MULTISELECT', filterType: 'select', required: true } as FilterSchemaField;
const said = (row: unknown) => collectSyncFilterErrors([space], { space: row }).space;

afterEach(() => i18n.changeLanguage('en-US'));

describe('what a sync filter that cannot be saved says', () => {
  // The API refuses these with the same sentences.
  it.each([
    ['nothing chosen', undefined, 'Select a space before saving. Each connector instance syncs exactly one space.'],
    [
      'two chosen',
      { operator: 'in', value: ['a', 'b'] },
      'Space has 2 selections. Narrow it down to one to continue, as each connector instance syncs exactly one space.',
    ],
    [
      'a rule it does not support',
      { operator: 'not_in', value: ['a'] },
      "Re-select the space to continue. The saved configuration uses an unsupported 'not_in' rule.",
    ],
  ])('%s', (_what, row, words) => {
    expect(said(row)).toBe(words);
  });

  it("is in the reader's language", async () => {
    await i18n.changeLanguage('de-DE');
    expect(said(undefined)).toMatch(/^Wählen Sie vor dem Speichern/);
  });

  it('is nothing for one chosen value', () => {
    expect(said({ operator: 'in', value: ['a'] })).toBeUndefined();
  });
});
