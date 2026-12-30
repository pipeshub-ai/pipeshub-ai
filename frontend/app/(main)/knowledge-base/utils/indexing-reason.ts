import type { TFunction } from 'i18next';
import { isWaitReasonText } from '@/lib/utils/wait-reason';

/** The lines any reader other than the uploader reads in place of a reason written for the uploader. */
export interface ReasonForOthers {
  /** When the uploader's name is not known. */
  unnamed: string;
  /** Interpolates `{{name}}`, the uploader's name. */
  named: string;
}

/**
 * Stored failure reasons that speak to the person who added the file, each with the keys of the lines any other reader
 * reads instead: someone else would take "you" for themselves. The server stores no code for these, so they are
 * matched by their exact words. None by default, so every reader reads a reason as it is stored.
 */
let spokenToUploader: ReadonlyMap<string, ReasonForOthers> = new Map();

/** Names the reasons that speak to the uploader, with the keys each reads as for anyone else; `undefined` names none. */
export function setReasonsSpokenToUploader(reasons: ReadonlyMap<string, ReasonForOthers> | undefined): void {
  spokenToUploader = reasons ?? new Map();
}

/** The server's `INDEXING_STOPPED`, compared by its exact words there too, so it can only be reworded where it is shown. */
const STOPPED_BY_ADMIN = 'Indexing of this file was stopped by an administrator. Reindex it to start again.';

/** The server's `ENRICHMENT_TOO_LARGE`, by its exact words. */
const TOO_LARGE_FOR_MODEL =
  "This file is searchable, but it is too large for the AI model to add extra details such as its topics and categories. An admin can lower the model's context length in Workspace → AI Models, then Reindex the file (for a file of a code repository, the whole repository). Splitting it into smaller files also helps.";

/** Whether a stored reason is written for the person who added the file. */
export function isSpokenToUploader(reason: string | null | undefined): boolean {
  const stored = reason?.trim();
  return !!stored && spokenToUploader.has(stored);
}

/** Who is reading a record's reason, as far as the reason cares. */
export interface IndexingReasonReader {
  /** The reader added the file, or the record names no uploader (its reason then reads as stored). */
  readerIsUploader: boolean;
  /** The uploader's name, for any other reader; `null` while unknown. */
  uploaderName?: string | null;
}

/**
 * A record's failure reason as this reader should read it. Only a viewer known to be the uploader gets their own
 * words; anyone else reads about the uploader, by name when it is known. The wait for parsing capacity reads in the
 * reader's language.
 */
export function indexingReasonFor<T extends string | null | undefined>(
  reason: T,
  t: TFunction,
  reader: IndexingReasonReader = { readerIsUploader: false },
): T | string {
  const stored = reason?.trim();
  // The server stores this one as a fixed English sentence and the UI recognises it by its wording, so every reader gets it translated.
  if (isWaitReasonText(stored)) return t('kb.indexingStatus.waitingForParsingCapacity');
  // As stored, it tells the reader of a repository's file to do what the server refuses for a single one.
  if (stored === STOPPED_BY_ADMIN) return t('kb.indexingStatus.stoppedByAdmin');
  if (stored === TOO_LARGE_FOR_MODEL) return t('kb.indexingStatus.tooLargeForModel');
  const forOthers = !reader.readerIsUploader && stored ? spokenToUploader.get(stored) : undefined;
  if (!forOthers) return reason;
  const name = reader.uploaderName?.trim();
  return name ? t(forOthers.named, { name }) : t(forOthers.unnamed);
}
