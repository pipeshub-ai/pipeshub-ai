import { describe, expect, it } from 'vitest';

import en from '@/lib/i18n/locales/en-US.json';
import { RECORD_TYPES } from '../record-type-labels';

describe('RECORD_TYPES', () => {
  it('names releases and iterations, which connectors store as records', () => {
    expect(RECORD_TYPES).toEqual(expect.arrayContaining(['RELEASE', 'ITERATION']));
    const labels: Record<string, string> = en.recordView.labels.recordTypes;
    expect(labels.RELEASE).toBe('Release');
    expect(labels.ITERATION).toBe('Iteration');
  });

  it('gives every record type an en-US label', () => {
    const labels: Record<string, string> = en.recordView.labels.recordTypes;
    expect(RECORD_TYPES.filter((type) => !labels[type])).toEqual([]);
  });
});
