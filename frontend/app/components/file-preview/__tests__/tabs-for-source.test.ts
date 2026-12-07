import { describe, expect, it } from 'vitest';
import { getTabsForSource, isNonFileRecord, tabAfterTabsChange } from '../utils';

const visible = (o?: Parameters<typeof getTabsForSource>[1]) =>
  getTabsForSource('collection' as never, o).filter((t) => t.visible).map((t) => t.id);

describe('getTabsForSource', () => {
  it('keeps Preview and File details for files', () => {
    expect(visible()).toEqual(['preview', 'file-details']);
  });

  it('swaps File details for Record details on non-file records', () => {
    expect(visible({ showRecordDetails: true })).toEqual(['preview', 'record-details']);
  });
});

describe('isNonFileRecord', () => {
  const rec = (record: object) => ({ record }) as never;

  it('is false for missing details and for uploaded files', () => {
    expect(isNonFileRecord(null)).toBe(false);
    expect(isNonFileRecord(rec({ recordType: 'FILE', origin: 'UPLOAD' }))).toBe(false);
  });

  it('is true for an uploaded file that has classification tags', () => {
    const upload = { recordType: 'FILE', origin: 'UPLOAD' };
    const tagged = { record: upload, metadata: { topics: [{ id: '1', name: 'policy' }] } } as never;
    expect(isNonFileRecord(tagged)).toBe(true);
    expect(isNonFileRecord({ record: upload, metadata: { topics: [] } } as never)).toBe(false);
  });

  it('is true for tickets and for connector files such as Jira attachments', () => {
    expect(isNonFileRecord(rec({ recordType: 'TICKET', origin: 'CONNECTOR' }))).toBe(true);
    expect(isNonFileRecord(rec({ recordType: 'FILE', origin: 'CONNECTOR' }))).toBe(true);
  });
});

describe('tabAfterTabsChange', () => {
  const ticketTabs = getTabsForSource('collection' as never, { showRecordDetails: true });
  const fileTabs = getTabsForSource('collection' as never);

  it('moves a requested File details to Record details once the record turns out to be a ticket', () => {
    expect(tabAfterTabsChange('file-details', ticketTabs)).toBe('record-details');
  });

  it('keeps a tab that is still visible', () => {
    expect(tabAfterTabsChange('file-details', fileTabs)).toBe('file-details');
    expect(tabAfterTabsChange('record-details', ticketTabs)).toBe('record-details');
  });

  it('falls back to Preview when the tab is gone and nothing replaces it', () => {
    expect(tabAfterTabsChange('file-details', getTabsForSource('collection' as never, { hideFileDetails: true }))).toBe('preview');
    expect(tabAfterTabsChange('record-details', fileTabs)).toBe('preview');
  });
});
