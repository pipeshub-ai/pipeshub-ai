import { forOrg } from '../../context/orgContext';
import { getDocumentRepository } from '../../repositories/document';
import type { DocumentRepository } from '../../repositories/document/types';
import { getOrgMetricsJobRepository } from '../../repositories/org-metrics-job';
import { docStore } from '../../repositories/store-select';
import type { StorageServiceAdapter } from '../../../modules/storage/adapter/base-storage.adapter';
import {
  FILE_VERSIONS_DEFAULTS,
  FILE_VERSIONS_TASK,
  MIN_FILE_VERSIONS_KEEP,
  pruneDocumentVersions,
} from '../../../modules/storage/utils/file-versions';
import { orgStorageAdapter } from '../../../modules/storage/utils/stored-storage-adapter';
import type { JanitorBatchResult, JanitorDeps, JanitorTask } from './types';

const PAGE = 200;

export interface FileVersionsTaskOptions {
  /** The org's own storage: each org may keep its files somewhere else. */
  adapter?: (orgId: string) => Promise<StorageServiceAdapter>;
  repo?: () => DocumentRepository;
  listOrgIds?: () => Promise<string[]>;
}

/** Removes the files of versions past `fileVersionsKeep` (never fewer than two) from versioned documents, org by org. */
export function createFileVersionsTask(
  _deps: JanitorDeps,
  opts: FileVersionsTaskOptions = {},
): JanitorTask {
  const adapter = opts.adapter ?? orgStorageAdapter;
  const repo = opts.repo ?? getDocumentRepository;
  const listOrgIds =
    opts.listOrgIds ??
    (async () =>
      (await getOrgMetricsJobRepository().listLiveOrgs()).map((o) => o._id));

  return {
    name: FILE_VERSIONS_TASK,
    intervalMs: 24 * 3600_000,
    leased: true,
    defaultEnabled: FILE_VERSIONS_DEFAULTS.enabled,
    defaultDryRun: FILE_VERSIONS_DEFAULTS.dryRun,
    settingKeys: ['fileVersionsKeep'],
    // On PostgreSQL the org list needs the jobs role; without it every pass would find no orgs.
    available: () => docStore() === 'mongo' || !!process.env.PG_JOBS_URL,
    async runBatch(ctx): Promise<JanitorBatchResult> {
      const result: JanitorBatchResult = {
        processed: 0,
        deleted: 0,
        skipped: 0,
        failed: 0,
        more: false,
      };
      let orgIds = Array.isArray(ctx.cursor.orgIds)
        ? (ctx.cursor.orgIds as string[])
        : undefined;
      let orgIndex = Number(ctx.cursor.orgIndex ?? 0);
      if (orgIds === undefined) {
        orgIds = await listOrgIds();
        orgIndex = 0;
      }
      const orgId = orgIds[orgIndex];
      if (orgId === undefined) {
        result.cursor = {};
        return result;
      }
      const afterId =
        typeof ctx.cursor.afterId === 'string' ? ctx.cursor.afterId : undefined;
      const keep = Math.max(
        MIN_FILE_VERSIONS_KEEP,
        ctx.settings.counts.fileVersionsKeep ?? 10,
      );
      const { dryRun } = ctx.task;
      const store = repo();
      const storage = dryRun
        ? undefined
        : await forOrg(orgId, `janitor:${FILE_VERSIONS_TASK}`, () =>
            adapter(orgId),
          );

      const docs = await forOrg(orgId, `janitor:${FILE_VERSIONS_TASK}`, () =>
        store.pageOverVersioned(orgId, keep, afterId, PAGE),
      );
      for (const doc of docs) {
        const item = `doc:${doc._id}`;
        if (ctx.attempts.blocked(item)) {
          result.skipped += 1;
          continue;
        }
        result.processed += 1;
        try {
          const outcome = await forOrg(
            orgId,
            `janitor:${FILE_VERSIONS_TASK}`,
            () =>
              pruneDocumentVersions(
                storage as StorageServiceAdapter,
                store,
                orgId,
                doc,
                keep,
                dryRun,
                ctx.logger,
              ),
          );
          result.deleted += outcome.pruned.length;
          if (outcome.failed.length > 0) {
            result.failed += outcome.failed.length;
            ctx.attempts.fail(item);
          } else {
            ctx.attempts.ok(item);
          }
        } catch (error) {
          result.failed += 1;
          ctx.attempts.fail(item);
          ctx.logger.warn('fileVersions: could not prune a document', {
            documentId: doc._id,
            error: error instanceof Error ? error.message : String(error),
          });
        }
      }

      if (docs.length === PAGE) {
        result.cursor = {
          orgIds,
          orgIndex,
          afterId: docs[docs.length - 1]?._id,
        };
        result.more = true;
      } else if (orgIndex + 1 < orgIds.length) {
        result.cursor = { orgIds, orgIndex: orgIndex + 1 };
        result.more = true;
      } else {
        result.cursor = {};
      }
      if (dryRun && result.deleted > 0) {
        ctx.logger.info(
          'fileVersions dry run: version files that would be removed',
          {
            orgId,
            versions: result.deleted,
          },
        );
      }
      return result;
    },
  };
}
