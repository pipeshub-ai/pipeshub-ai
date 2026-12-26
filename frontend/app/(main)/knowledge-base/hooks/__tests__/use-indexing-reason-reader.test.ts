/**
 * Who reads a record's failure reason: the uploader reads the words written for them, anyone else reads about the
 * uploader by name, and a record that names no uploader (a connector item) reads as stored.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { renderHook } from '@testing-library/react';
import { setReasonsSpokenToUploader } from '../../utils/indexing-reason';
import { useIndexingReasonReader } from '../use-indexing-reason-reader';

const lookups: Array<string | null | undefined> = [];

vi.mock('@/lib/hooks/use-user-directory-entry', () => ({
  useUserDirectoryEntry: (id: string | null | undefined) => {
    lookups.push(id);
    return id === 'uploader' ? { userId: 'uploader', name: 'Ana Lima' } : null;
  },
}));

vi.mock('@/lib/store/user-store', () => ({
  useUserStore: (select: (s: { profile: { userId: string } }) => unknown) => select({ profile: { userId: 'viewer' } }),
}));

const TO_YOU = 'You have no access to the folder this came from, so this file was not indexed.';

beforeEach(() => {
  lookups.length = 0;
  setReasonsSpokenToUploader(new Map([[TO_YOU, { unnamed: 'k.unnamed', named: 'k.named' }]]));
});
afterEach(() => setReasonsSpokenToUploader(undefined));

describe('useIndexingReasonReader', () => {
  it('names the uploader to anyone else', () => {
    const { result } = renderHook(() => useIndexingReasonReader('uploader', TO_YOU));
    expect(result.current).toEqual({ readerIsUploader: false, uploaderName: 'Ana Lima' });
  });

  it('speaks to the uploader, and looks nobody up', () => {
    const { result } = renderHook(() => useIndexingReasonReader('viewer', TO_YOU));
    expect(result.current.readerIsUploader).toBe(true);
    expect(lookups.every((id) => id == null)).toBe(true);
  });

  it('reads as stored when the record names no uploader', () => {
    const { result } = renderHook(() => useIndexingReasonReader(null, TO_YOU));
    expect(result.current.readerIsUploader).toBe(true);
  });

  it('looks nobody up for a reason that reads the same for anyone', () => {
    renderHook(() => useIndexingReasonReader('uploader', 'Unsupported file type'));
    expect(lookups.every((id) => id == null)).toBe(true);
  });
});
