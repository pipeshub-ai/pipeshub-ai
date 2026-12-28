/**
 * The citation backfill (MEM-V2-CIT-5, design 3.15): answer citations stored before the answer path emitted
 * `blockId` and `blockHash` get them where the query service still finds the cited block at its position with the
 * same text. Every other citation is left as it is: no quote or span is invented, and no verification row is written
 * (a citation reads `unverified` until the verifier checks it).
 *
 * A leased janitor task, org by org in citation-id order, for the orgs whose citations may be checked at all
 * (`citationChecksOn`). An org whose pass reached its last citation is marked done in the key-value store and is not
 * read again; the org erase removes the mark.
 */
import { forOrg } from '../../../libs/context/orgContext';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import type { ConversationRepository } from '../../../libs/repositories/conversation/types';
import { getOrgMetricsJobRepository } from '../../../libs/repositories/org-metrics-job';
import { docStore } from '../../../libs/repositories/store-select';
import type { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import type {
  JanitorBatchResult,
  JanitorTask,
} from '../../../libs/services/janitor/types';
import { classifyError } from '../../../libs/utils/error-class';
import { CITATION_BACKFILL_DONE_PREFIX } from '../../../libs/utils/citation-parked-keys';
import { agentHarnessSwitchedOn } from '../../agent-harness/config';
import type { VerifierCitation } from '../adapters/query-citation-verifier';
import {
  citationChecksOn,
  citationTriggerDeps,
} from './citation-verification-triggers';

export const CITATION_BACKFILL_TASK = 'citationBackfill';
/** Citations read per batch: one request to the query service at most (`CITATIONS_PER_REQUEST`). */
export const BACKFILL_PAGE = 100;
// What the query service reads of a citation to find its block (`citation_verifier/backfill.py`).
const LOCATE_FIELDS = [
  'recordId',
  'blockNum',
  'blockType',
  'blockText',
  'origin',
  'sourceKind',
  'recordDeleted',
] as const;

export interface CitationBackfillOptions {
  listOrgIds: () => Promise<string[]>;
  repo: () => Pick<
    ConversationRepository,
    'citationsAfter' | 'fillCitationBlocks'
  >;
  available: () => boolean;
}

const defaults: CitationBackfillOptions = {
  listOrgIds: async () =>
    (await getOrgMetricsJobRepository().listLiveOrgs()).map((org) => org._id),
  repo: getConversationRepository,
  // As the citation sweep: only with the harness switched on; on PostgreSQL the org list needs the jobs role.
  available: () =>
    agentHarnessSwitchedOn() &&
    (docStore() === 'mongo' || !!process.env.PG_JOBS_URL),
};

export function createCitationBackfillTask(
  kv: Pick<KeyValueStoreService, 'get' | 'set'>,
  overrides: Partial<CitationBackfillOptions> = {},
): JanitorTask {
  const options = { ...defaults, ...overrides };
  const doneKey = (orgId: string): string =>
    `${CITATION_BACKFILL_DONE_PREFIX}${orgId}`;
  return {
    name: CITATION_BACKFILL_TASK,
    intervalMs: 3600_000,
    leased: true,
    defaultEnabled: true,
    // It only adds two references to a citation that has none: nothing is removed or overwritten.
    defaultDryRun: false,
    settingKeys: [],
    available: () => options.available(),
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
        orgIds = await options.listOrgIds();
        orgIndex = 0;
      }
      const orgId = orgIds[orgIndex];
      if (orgId === undefined) {
        result.cursor = {};
        return result;
      }
      const nextOrg = (): JanitorBatchResult => ({
        ...result,
        more: true,
        cursor: { orgIds, orgIndex: orgIndex + 1 },
      });
      const deps = citationTriggerDeps();
      const locator = deps.locator;
      if (
        locator === null ||
        (await kv.get<string>(doneKey(orgId))) !== null ||
        !(await citationChecksOn(orgId, deps))
      )
        return nextOrg();
      const after =
        typeof ctx.cursor.after === 'string' ? ctx.cursor.after : undefined;
      return forOrg(orgId, `janitor:${CITATION_BACKFILL_TASK}`, async () => {
        const repo = options.repo();
        const page = await repo.citationsAfter(orgId, {
          limit: BACKFILL_PAGE,
          ...(after !== undefined ? { after } : {}),
        });
        const wanted: VerifierCitation[] = page
          .filter((c) => !('blockId' in c.metadata))
          .map((c) => ({
            citationId: c._id,
            // On the citation itself, not in its metadata: a web citation names no record.
            citationType: c.citationType,
            ...Object.fromEntries(
              LOCATE_FIELDS.filter((k) => k in c.metadata).map((k) => [
                k,
                c.metadata[k],
              ]),
            ),
          }));
        if (wanted.length > 0) {
          try {
            const found = await locator.locateBlocks(orgId, wanted);
            result.processed = ctx.task.dryRun
              ? found.length
              : await repo.fillCitationBlocks(orgId, found);
          } catch (error) {
            // An outage is not "no block": the page is tried again on the next run, from the same place.
            result.failed = wanted.length;
            ctx.logger.warn('citation_backfill.page_failed', {
              org_id: orgId,
              error_class: classifyError(error),
            });
            return { ...result, more: false, cursor: ctx.cursor };
          }
        }
        result.skipped = page.length - result.processed;
        if (page.length < BACKFILL_PAGE) {
          // Epoch ms UTC, as every stored time.
          if (!ctx.task.dryRun) {
            // secret-writes: not a configuration key (when an org was finished, plain text by the key registry, never a secret)
            await kv.set(doneKey(orgId), String(ctx.now.getTime()));
          }
          return nextOrg();
        }
        return {
          ...result,
          more: true,
          cursor: { orgIds, orgIndex, after: page.at(-1)?._id },
        };
      });
    },
  };
}
