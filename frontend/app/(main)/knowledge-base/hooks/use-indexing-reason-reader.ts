'use client';

import { useUserDirectoryEntry } from '@/lib/hooks/use-user-directory-entry';
import { useUserStore } from '@/lib/store/user-store';
import { isSpokenToUploader, type IndexingReasonReader } from '../utils/indexing-reason';

/**
 * How the viewer reads a record's failure reason: in the words written for them when they added the file (or when the
 * record names no uploader, as a connector item does), else about the uploader by name. The name is looked up only for
 * a reason that is written for the uploader.
 */
export function useIndexingReasonReader(
  uploadedBy: string | null | undefined,
  reason: string | null | undefined,
): IndexingReasonReader {
  const viewerId = useUserStore((s) => s.profile?.userId);
  const uploader = uploadedBy?.trim() || null;
  const readerIsUploader = !uploader || (Boolean(viewerId) && uploader === viewerId);
  const entry = useUserDirectoryEntry(!readerIsUploader && isSpokenToUploader(reason) ? uploader : null);
  return { readerIsUploader, uploaderName: entry?.name ?? null };
}
