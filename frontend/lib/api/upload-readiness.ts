import { apiClient } from '@/lib/api';
import { isRequestCancelledError } from '@/lib/api/api-error';
import { captureSession, failOnSessionEnd, onSessionEnd } from '@/lib/api/session-cache';
import { missingSetupOf } from '@/lib/api/setup-required';
import type { SetupKind } from '@/lib/store/setup-required-store';

/** `pictures` are files only an AI model can read; the other files need none. */
export type UploadKind = 'files' | 'pictures' | 'attachment';

// The same endings as `NEEDS_MODEL` in the server's `default-chat-model.ts`.
const PICTURE = /\.(png|jpe?g|webp|gif|bmp|tiff?|svg|heic|heif)$/i;

// Ready stays ready for a while: the picker must open inside the click that asked for it.
const READY_FOR_MS = 60_000;
const readyAt = new Map<UploadKind, number>();
// Another sign-in, or another server, has its own setup to ask about.
onSessionEnd(() => readyAt.clear());

/** True while a recent answer said an upload of this kind would pass. */
export const uploadKnownReady = (kind: UploadKind): boolean => Date.now() - (readyAt.get(kind) ?? 0) < READY_FOR_MS;

/**
 * Asks the server whether an upload would be accepted before a file is sent. When something is missing the
 * client's setup card has already opened (the API client does it for any refusal) and this answers false;
 * any other failure answers true, as the upload routes do for a setting they cannot read.
 */
export async function checkUploadReady(kind: UploadKind): Promise<boolean> {
  return (await missingForUpload(kind)) === null;
}

/** What an upload of this kind still needs; null when it may go, and empty when the session ended first. */
async function missingForUpload(kind: UploadKind): Promise<SetupKind[] | null> {
  if (uploadKnownReady(kind)) return null;
  const sameSession = captureSession();
  try {
    // A made-up name stands for any picture, so no real file name ends up in an address.
    const params = kind === 'pictures' ? { kind: 'files', name: 'file.png' } : { kind };
    // After a sign-out the client never settles this request, and whoever waits for it would wait for good.
    await failOnSessionEnd(apiClient.get('/api/v1/knowledgebase/upload-readiness', { params, suppressErrorToast: true }));
    if (!sameSession()) return [];
    readyAt.set(kind, Date.now());
    return null;
  } catch (error) {
    // The account changed: what was asked for belongs to the session that ended.
    if (!sameSession() || isRequestCancelledError(error)) return [];
    // Any other failure lets the upload go, as the upload routes do; remembered too, so the next click opens the picker at once.
    const missing = missingSetupOf(error);
    if (missing === null) readyAt.set(kind, Date.now());
    return missing;
  }
}

/**
 * The chosen files that cannot go yet: pictures, while no AI model is set up. The server refuses a whole request
 * over one of them, so they are taken out before sending and the other files still go. When something every file
 * needs is missing too, none is taken out: the server refuses them all and names everything at once.
 */
export async function refusedPictures<T extends { file: File }>(entries: readonly T[]): Promise<T[]> {
  const pictures = entries.filter((entry) => PICTURE.test(entry.file.name));
  if (pictures.length === 0) return [];
  const missing = await missingForUpload('pictures');
  return missing?.length === 1 && missing[0] === 'llm' ? pictures : [];
}
