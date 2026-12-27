import { GoneError } from '../../../libs/errors/http.errors';
import { taskSwitches } from '../../../libs/janitor/data-retention';
import { getDocumentRepository } from '../../../libs/repositories/document';
import { DocumentRepository } from '../../../libs/repositories/document/types';
import { readJanitorRetention } from '../../../libs/services/janitor/settings';
import { Logger } from '../../../libs/services/logger.service';
import { StorageServiceAdapter } from '../adapter/base-storage.adapter';
import { Document, DocumentVersion } from '../types/storage.service.types';

export const FILE_VERSIONS_TASK = 'fileVersions';
export const FILE_VERSIONS_DEFAULTS = { enabled: true, dryRun: true };

/** Fewer kept versions would leave nothing to roll back to. */
export const MIN_FILE_VERSIONS_KEEP = 2;

const VENDOR_KEYS = ['s3', 'azureBlob', 'gcs', 'local'] as const;

function storedUrl(
  entry: Pick<Document, 's3' | 'azureBlob' | 'gcs' | 'local'>,
): string | undefined {
  for (const key of VENDOR_KEYS) {
    const info = entry[key];
    const url = info?.localPath ?? info?.url;
    if (url) return url;
  }
  return undefined;
}

/** The versions of `doc` past the newest `keep` whose files can go: still stored, numbered, and not the current file. */
export function versionsToPrune(
  doc: Pick<Document, 'versionHistory' | 's3' | 'azureBlob' | 'gcs' | 'local'>,
  keep: number,
): DocumentVersion[] {
  const history = doc.versionHistory ?? [];
  const limit = Math.max(MIN_FILE_VERSIONS_KEEP, Math.floor(keep));
  const current = storedUrl(doc);
  return history
    .slice(0, Math.max(0, history.length - limit))
    .filter(
      (v) =>
        v.prunedAt === undefined &&
        typeof v.version === 'number' &&
        storedUrl(v) !== undefined &&
        storedUrl(v) !== current,
    );
}

/** 410 for a version whose file the version limit removed; the entry stays so later numbers do not shift. */
export function assertVersionStored(
  document: Pick<Document, 'versionHistory'>,
  version: number | undefined,
): void {
  if (
    version !== undefined &&
    document.versionHistory?.[version]?.prunedAt !== undefined
  ) {
    throw new GoneError(
      `The file of version ${version} was removed by the version limit`,
    );
  }
}

export interface PruneOutcome {
  /** Versions whose files were removed (or would be, on a dry run). */
  pruned: number[];
  /** Versions whose file could not be removed; they stay as they were. */
  failed: number[];
}

/**
 * Removes the files of the versions past the newest `keep`, then stamps those entries pruned in one write.
 * A file already gone counts as removed. On a dry run nothing changes.
 */
export async function pruneDocumentVersions(
  adapter: StorageServiceAdapter,
  repo: Pick<DocumentRepository, 'markVersionsPruned'>,
  orgId: string,
  doc: Document,
  keep: number,
  dryRun: boolean,
  logger: Logger,
): Promise<PruneOutcome> {
  const candidates = versionsToPrune(doc, keep);
  const outcome: PruneOutcome = { pruned: [], failed: [] };
  if (candidates.length === 0) return outcome;
  if (dryRun) {
    outcome.pruned = candidates.map((v) => v.version as number);
    return outcome;
  }
  for (const v of candidates) {
    const target: Document = {
      ...doc,
      s3: v.s3,
      azureBlob: v.azureBlob,
      gcs: v.gcs,
      local: v.local,
    };
    try {
      await adapter.deleteObject(target);
      outcome.pruned.push(v.version as number);
    } catch (error) {
      outcome.failed.push(v.version as number);
      logger.warn('fileVersions: could not remove a version file', {
        documentId: doc._id,
        version: v.version,
        error: error instanceof Error ? error.message : String(error),
      });
    }
  }
  if (outcome.pruned.length > 0) {
    // `doc` may be stale: a version moved meanwhile keeps its entry, so its file at the new place is pruned next time.
    const storedAt: Record<number, string> = {};
    for (const v of candidates)
      storedAt[v.version as number] = storedUrl(v) as string;
    await repo.markVersionsPruned(
      orgId,
      doc._id,
      outcome.pruned,
      Date.now(),
      storedAt,
    );
  }
  return outcome;
}

/** Applies the version limit to a document that just gained a version, when the task is live; never throws. */
export async function pruneAfterNewVersion(
  adapter: () => Promise<StorageServiceAdapter>,
  document: Document,
  logger: Logger,
): Promise<void> {
  try {
    const settings = await readJanitorRetention();
    if (settings === undefined) return;
    const { enabled, dryRun } = taskSwitches(
      settings,
      FILE_VERSIONS_TASK,
      FILE_VERSIONS_DEFAULTS,
    );
    if (!enabled || dryRun) return;
    await pruneDocumentVersions(
      await adapter(),
      getDocumentRepository(),
      document.orgId,
      document,
      settings.counts.fileVersionsKeep ?? 10,
      false,
      logger,
    );
  } catch (error) {
    logger.warn('fileVersions: could not apply the version limit', {
      documentId: document._id,
      error: error instanceof Error ? error.message : String(error),
    });
  }
}
