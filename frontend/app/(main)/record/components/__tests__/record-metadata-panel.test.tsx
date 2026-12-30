import React from 'react';
import fs from 'node:fs';
import path from 'node:path';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import type { RecordDetailsResponse } from '@/app/(main)/knowledge-base/types';

vi.mock('@/config', () => ({ useRecordDetailsExtras: () => null }));
vi.mock('@/app/components/file-preview/open-in-graph-link', () => ({ OpenInGraphLink: () => null }));

import { RecordMetadataPanel } from '../record-metadata-panel';

afterEach(cleanup);

function details(record: Partial<RecordDetailsResponse['record']>): RecordDetailsResponse {
  return {
    record: {
      id: 'r1',
      recordName: 'Plan.pdf',
      recordType: 'FILE',
      origin: 'UPLOAD',
      createdAtTimestamp: Date.UTC(2024, 0, 10, 12),
      updatedAtTimestamp: Date.UTC(2024, 5, 10, 12),
      indexingStatus: 'COMPLETED',
      version: 1,
      fileRecord: null,
      mailRecord: null,
      ticketRecord: null,
      ...record,
    } as RecordDetailsResponse['record'],
    knowledgeBase: null,
    folder: null,
    permissions: [],
    metadata: {},
  } as unknown as RecordDetailsResponse;
}

const renderPanel = (record: Partial<RecordDetailsResponse['record']>) =>
  render(
    <Theme>
      <RecordMetadataPanel recordDetails={details(record)} />
    </Theme>,
  );

/** The value cell of the row whose label is `label`. */
function rowValue(label: string): string {
  const labelEl = screen.getByText(label);
  return (labelEl.parentElement?.textContent ?? '').slice(label.length);
}

describe('RecordMetadataPanel version date', () => {
  it('shows no Version date row when the record carries no source version time', () => {
    renderPanel({});
    expect(screen.queryByText('Version date')).toBeNull();
    renderPanel({ sourceVersionTimestamp: null });
    expect(screen.queryByText('Version date')).toBeNull();
  });

  it('shows the Version date between Created and Updated, formatted like them', () => {
    // Noon of 15 March in the zone the test runs in: the panel formats a timestamp in the reader's zone, as Created and Updated.
    const at = new Date(2024, 2, 15, 12).getTime();
    renderPanel({ sourceVersionTimestamp: at });
    expect(screen.getByText('Version date')).toBeTruthy();
    const labels = Array.from(document.querySelectorAll('span, p'))
      .map((el) => el.textContent)
      .filter((text) => text === 'Created at' || text === 'Version date' || text === 'Updated at');
    expect(labels).toEqual(['Created at', 'Version date', 'Updated at']);
    expect(rowValue('Version date')).toBe('15 Mar 2024');
  });
});

describe('RecordMetadataPanel document date', () => {
  it('shows no Document date row when none was stated', () => {
    renderPanel({});
    expect(screen.queryByText('Document date')).toBeNull();
    renderPanel({ statedDocumentDate: null });
    expect(screen.queryByText('Document date')).toBeNull();
  });

  // A calendar-day string: shown as stated, never shifted by the viewer's time zone.
  it('shows the stated day and that a user stated it, without naming them', () => {
    renderPanel({ statedDocumentDate: '2023-11-05', statedDocumentDateVia: 'user' });
    expect(rowValue('Document date')).toBe('2023-11-05 (stated by a user)');
  });

  it('reads an unknown stater as a user', () => {
    renderPanel({ statedDocumentDate: '2023-11-05', statedDocumentDateVia: null });
    expect(rowValue('Document date')).toBe('2023-11-05 (stated by a user)');
  });

  it('says an app stated it', () => {
    renderPanel({ statedDocumentDate: '2023-11-05', statedDocumentDateVia: 'app' });
    expect(rowValue('Document date')).toBe('2023-11-05 (stated by an app)');
  });
});

describe('record view date keys', () => {
  const dir = path.resolve(__dirname, '../../../../../lib/i18n/locales');
  const files = fs.readdirSync(dir).filter((f) => f.endsWith('.json'));

  it('finds every locale file', () => {
    expect(files.length).toBeGreaterThanOrEqual(11);
  });

  it.each(files)('%s carries the version and document date strings', (file) => {
    const labels = JSON.parse(fs.readFileSync(path.join(dir, file), 'utf8')).recordView.labels;
    for (const key of ['versionDate', 'documentDate', 'statedByUser', 'statedByApp']) {
      expect(typeof labels[key], `${file}: recordView.labels.${key}`).toBe('string');
    }
    expect(labels.statedBy).toBeUndefined();
    expect(labels.statedByUploader).toBeUndefined();
  });
});
