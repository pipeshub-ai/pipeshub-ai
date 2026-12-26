import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

vi.mock('@/config', () => ({ useRecordDetailsExtras: () => null }));

import { RecordMetadataPanel } from '../record-metadata-panel';
import type { RecordDetailsResponse } from '@/app/(main)/knowledge-base/types';

afterEach(cleanup);

const details = (record: Record<string, unknown>) =>
  ({
    record: {
      id: 'r1',
      recordName: 'big.pdf',
      recordType: 'FILE',
      origin: 'UPLOAD',
      mimeType: 'application/pdf',
      version: 1,
      createdAtTimestamp: 1,
      updatedAtTimestamp: 1,
      ...record,
    },
    knowledgeBase: { id: 'kb1', name: 'Docs' },
    folder: null,
    metadata: {},
    permissions: [],
  }) as unknown as RecordDetailsResponse;

const renderPanel = (record: Record<string, unknown>) =>
  render(
    <Theme>
      <RecordMetadataPanel recordDetails={details(record)} />
    </Theme>,
  );

describe('RecordMetadataPanel indexing status', () => {
  it('shows why a file was refused as text, without a hover', () => {
    const reason = 'This PDF has 501 pages; PDFs over 500 pages are not indexed.';
    renderPanel({ indexingStatus: 'FILE_TYPE_NOT_SUPPORTED', reason });
    expect(screen.getByText(reason)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Indexing failure details' })).toBeNull();
  });

  it('keeps a completed file\'s note behind the info button', () => {
    renderPanel({ indexingStatus: 'COMPLETED', indexingNote: 'Only the first 200 pages are indexed.' });
    expect(screen.queryByText('Only the first 200 pages are indexed.')).toBeNull();
    expect(screen.getByRole('button', { name: 'Indexing note' })).toBeTruthy();
  });

  it('shows no reason line for a completed file without a note', () => {
    renderPanel({ indexingStatus: 'COMPLETED', reason: 'Classification was skipped' });
    expect(screen.queryByText('Classification was skipped')).toBeNull();
  });
});
