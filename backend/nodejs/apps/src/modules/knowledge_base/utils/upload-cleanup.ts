import axios from 'axios';
import { installUpstreamLogging } from '../../../libs/http/upstream-call';
import { Logger } from '../../../libs/services/logger.service';
import { ConnectorServiceCommand } from '../../../libs/commands/connector_service/connector.service.command';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import { mapWithConcurrency } from '../../../libs/utils/concurrency.util';

const axiosInstance = axios.create({ maxRedirects: 0 });
installUpstreamLogging(axiosInstance);

const PURGE_CONCURRENCY = 4;
/** After this the abandoned-upload sweep owns whatever is left. */
export const UPLOAD_CLEANUP_TIMEOUT_MS = 15_000;
const ABANDON_TIMEOUT_MS = 10_000;
/** The KB service's cap per abandon call. */
const ABANDON_MAX_IDS = 500;

const statusOf = (error: unknown): number | undefined =>
  axios.isAxiosError(error) ? error.response?.status : undefined;

/**
 * Removes the storage documents one upload request made for files that never
 * got a record. Nothing here throws: what it cannot remove is left to the
 * abandoned-upload sweep.
 *
 * Every id passed in was created by this request: uploads send no
 * Idempotency-Key, so storage never answers with another request's document.
 * If that ever changes, `purgeUnreferenced` must skip replayed documents.
 */
export interface UploadCleanup {
  /** The indexing service said it made no record for these: purge them now. */
  purgeUnreferenced(documentIds: string[]): Promise<void>;
  /** The outcome is unknown (5xx, timeout, throw): the KB service purges the ones no record lists. */
  abandon(documentIds: string[]): Promise<void>;
  /** A direct upload never finished: storage removes the row only if the file is absent. */
  abort(documentId: string): Promise<void>;
}

/** Asks storage to drop a direct upload whose bytes never arrived; failures are logged only. */
export const abortDirectUpload = async (
  storageUrl: string,
  storageToken: string,
  documentId: string,
  logger: Logger,
): Promise<void> => {
  try {
    await axiosInstance.post(
      `${storageUrl}/api/v1/document/internal/${encodeURIComponent(documentId)}/abortDirectUpload`,
      {},
      { headers: { Authorization: `Bearer ${storageToken}` } },
    );
  } catch (error: unknown) {
    logger.warn('Could not remove the placeholder of a failed upload', {
      documentId,
      status: statusOf(error),
      error: error instanceof Error ? error.message : String(error),
    });
  }
};

export function createUploadCleanup(opts: {
  storageUrl: () => Promise<string>;
  storageToken: string;
  connectorBackend: string;
  kbId: string;
  headers: Record<string, string>;
  logger: Logger;
}): UploadCleanup {
  const { storageToken, connectorBackend, kbId, headers, logger } = opts;
  const unique = (ids: string[]): string[] => [
    ...new Set(ids.filter((id) => typeof id === 'string' && id !== '')),
  ];

  return {
    async purgeUnreferenced(documentIds) {
      const ids = unique(documentIds);
      if (ids.length === 0) return;
      let storageUrl: string;
      try {
        storageUrl = await opts.storageUrl();
      } catch (error: unknown) {
        logger.warn('Could not purge the files of failed uploads', {
          count: ids.length,
          error: error instanceof Error ? error.message : String(error),
        });
        return;
      }
      await mapWithConcurrency(ids, PURGE_CONCURRENCY, async (documentId) => {
        try {
          await axiosInstance.delete(
            `${storageUrl}/api/v1/document/internal/${encodeURIComponent(documentId)}/purge`,
            { headers: { Authorization: `Bearer ${storageToken}` } },
          );
        } catch (error: unknown) {
          const status = statusOf(error);
          if (status === 404) return;
          logger.warn('Could not purge the file of a failed upload', {
            documentId,
            status,
          });
        }
      });
    },

    async abandon(documentIds) {
      const ids = unique(documentIds);
      for (let i = 0; i < ids.length; i += ABANDON_MAX_IDS) {
        const chunk = ids.slice(i, i + ABANDON_MAX_IDS);
        try {
          const response = await new ConnectorServiceCommand({
            uri: `${connectorBackend}/api/v1/kb/${encodeURIComponent(kbId)}/uploads/abandon`,
            method: HttpMethod.POST,
            headers: { ...headers, 'Content-Type': 'application/json' },
            body: { documentIds: chunk },
            timeoutMs: ABANDON_TIMEOUT_MS,
          }).execute();
          if (response.statusCode < 200 || response.statusCode >= 300) {
            logger.warn('abandon failed', {
              count: chunk.length,
              status: response.statusCode,
            });
          }
        } catch (error: unknown) {
          logger.warn('abandon failed', {
            count: chunk.length,
            error: error instanceof Error ? error.message : String(error),
          });
        }
      }
    },

    async abort(documentId) {
      let storageUrl: string;
      try {
        storageUrl = await opts.storageUrl();
      } catch (error: unknown) {
        logger.warn('Could not remove the placeholder of a failed upload', {
          documentId,
          error: error instanceof Error ? error.message : String(error),
        });
        return;
      }
      await abortDirectUpload(storageUrl, storageToken, documentId, logger);
    },
  };
}

/** Runs `work` but returns after `ms` at the latest; the sweep picks up what it did not finish. */
export const withinCleanupBudget = async (
  work: Promise<void>,
  logger: Logger,
  ms: number = UPLOAD_CLEANUP_TIMEOUT_MS,
): Promise<void> => {
  let timer: NodeJS.Timeout | undefined;
  const timedOut = new Promise<'timeout'>((resolve) => {
    timer = setTimeout(() => {
      resolve('timeout');
    }, ms);
    timer.unref();
  });
  try {
    const outcome = await Promise.race([
      work.then(() => 'done' as const),
      timedOut,
    ]);
    if (outcome === 'timeout') {
      logger.warn(
        'Cleanup of failed uploads did not finish in time; the sweep removes the rest',
        {
          timeout_ms: ms,
        },
      );
    }
  } catch (error: unknown) {
    logger.warn('Cleanup of failed uploads failed', {
      error: error instanceof Error ? error.message : String(error),
    });
  } finally {
    if (timer) clearTimeout(timer);
  }
};
