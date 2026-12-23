import { apiClient } from '@/lib/api';
import { missingSetupOf } from '@/lib/api/setup-required';

export type UploadKind = 'files' | 'attachment';

// Ready stays ready for a while: the picker must open inside the click that asked for it.
const READY_FOR_MS = 60_000;
const readyAt = new Map<UploadKind, number>();

/** True while a recent answer said an upload of this kind would pass. */
export const uploadKnownReady = (kind: UploadKind): boolean => Date.now() - (readyAt.get(kind) ?? 0) < READY_FOR_MS;

// The server reads only the extension, so one name per extension keeps the address short.
const byExtension = (fileNames: readonly string[]): string[] => {
  const seen = new Map<string, string>();
  for (const name of fileNames) {
    const ext = name.includes('.') ? name.slice(name.lastIndexOf('.') + 1).toLowerCase() : '';
    if (ext && !seen.has(ext)) seen.set(ext, `x.${ext}`);
  }
  return [...seen.values()];
};

/**
 * Asks the server whether an upload would be accepted before a file is sent. When something is missing the
 * client's setup card has already opened (the API client does it for any refusal) and this answers false;
 * any other failure answers true, as the upload routes do for a setting they cannot read.
 */
export async function checkUploadReady(kind: UploadKind, fileNames: readonly string[] = []): Promise<boolean> {
  const names = byExtension(fileNames);
  if (names.length === 0 && uploadKnownReady(kind)) return true;
  try {
    await apiClient.get('/api/v1/knowledgebase/upload-readiness', {
      params: { kind, ...(names.length ? { name: names } : {}) },
      suppressErrorToast: true,
    });
    if (names.length === 0) readyAt.set(kind, Date.now());
    return true;
  } catch (error) {
    return missingSetupOf(error) === null;
  }
}
