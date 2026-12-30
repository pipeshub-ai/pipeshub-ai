/**
 * How stored documents are removed for good, in one place for every controller that removes them: files first, rows
 * last. A row is the only record of where its files are, so a row whose files could not all be removed is kept, and the
 * call fails so the caller retries.
 */
import { StorageServiceAdapter } from '../adapter/base-storage.adapter';
import { Document } from '../types/storage.service.types';
import { ServiceUnavailableError } from '../../../libs/errors/http.errors';
import { Logger } from '../../../libs/services/logger.service';
import { storageCause } from '../providers/vendor-failure';
import {
  getDocumentRepository,
  type ConnectorScope,
} from '../../../libs/repositories/document';
import {
  getArtifactSetRoot,
  getDocumentRootPath,
  storageUnavailable,
  storedCopies,
} from '../utils/utils';

// Rebuilt from the set's ids rather than read from the stored root, so a
// damaged row can never point a tree delete anywhere else. `rev` is the set's
// key, so a stored write's own set rebuilds to its own root here and in code
// built before writes had their own sets.
export function artifactSetRootOf(document: {
  orgId: unknown;
  artifactSet?: { virtualRecordId: string; rev: string };
}): string | null {
  const set = document.artifactSet;
  return set
    ? getArtifactSetRoot(String(document.orgId), set.virtualRecordId, set.rev)
    : null;
}

/**
 * Removes each document's files, then its row. Besides the copies the row names,
 * the document's own folder goes: a write cut short before its row was saved
 * leaves its file there, named by no copy.
 */
export async function purgeStoredDocuments(
  adapter: StorageServiceAdapter,
  documents: Document[],
  orgId: string,
  claims?: number[],
): Promise<void> {
  for (const document of documents) {
    const artifactRoot = artifactSetRootOf(document);
    if (artifactRoot !== null) {
      try {
        await adapter.deleteTree(artifactRoot);
      } catch (error) {
        throw storageUnavailable(
          'Could not remove the stored files; the document was kept so the removal can be retried',
          error,
        );
      }
    }
    for (const copy of storedCopies(document)) {
      try {
        await adapter.deleteObject(copy);
      } catch (error) {
        throw storageUnavailable(
          'Could not remove the stored file; the document was kept so the removal can be retried',
          error,
        );
      }
    }
    if (artifactRoot === null) {
      try {
        await adapter.deleteTree(
          getDocumentRootPath(
            orgId,
            document._id,
            undefined,
            document.documentPath,
          ),
        );
      } catch (error) {
        throw storageUnavailable(
          'Could not remove the stored files; the document was kept so the removal can be retried',
          error,
        );
      }
    }
    if (claims === undefined) {
      await getDocumentRepository().remove(document._id, orgId);
    } else {
      await getDocumentRepository().removeClaimedArtifactSet(
        document._id,
        orgId,
        claims,
      );
    }
  }
}

/** A release this process is running. Its callers may stop waiting before it ends, and ask again. */
interface Release {
  done: Promise<number>;
  waiting: number;
}
const releases = new Map<string, Release>();

/** How long a call waits for its release: less than the 300 s after which the service that asks hangs up. */
const RELEASE_WAIT_MS = 240_000;
/** Documents outside the connector's folders whose files are removed at the same time. */
const RELEASE_CONCURRENCY = 8;

/**
 * Removes a connector's files, then its rows: the trees under its prefixes, then
 * the folder of each tagged document filed elsewhere (e.g. the flat
 * records/<vrid> path). If any of those cannot be removed, every row is kept and
 * the call fails, so the caller's release stays pending and is retried. Returns
 * the number of rows removed.
 *
 * A large connector takes longer than a caller waits. The release then goes on without it and the call returns null; a
 * repeated call joins the release under way instead of starting another beside it.
 */
export async function deleteConnectorDocuments(
  adapter: StorageServiceAdapter,
  orgId: string,
  scope: ConnectorScope,
  logger: Logger,
  waitMs = RELEASE_WAIT_MS,
): Promise<number | null> {
  const key = `${orgId}/${scope.connectorId}`;
  let release = releases.get(key);
  if (release === undefined) {
    const started: Release = {
      done: releaseConnector(adapter, orgId, scope, logger),
      waiting: 0,
    };
    void started.done
      .then(
        (deleted) => {
          logger.info('Deleted storage documents for a connector', {
            connector_id: scope.connectorId,
            deleted,
          });
        },
        (error: unknown) => {
          // A caller that still waits gets the error, and its request logs it.
          if (started.waiting > 0) return;
          logger.warn(
            'A connector storage release failed after its last caller left',
            {
              connector_id: scope.connectorId,
              error_type: error instanceof Error ? error.name : typeof error,
              ...storageCause(error),
            },
          );
        },
      )
      .finally(() => releases.delete(key));
    releases.set(key, started);
    release = started;
  }
  let timer: NodeJS.Timeout | undefined;
  release.waiting += 1;
  try {
    return await Promise.race([
      release.done,
      new Promise<null>((resolve) => {
        timer = setTimeout(() => {
          resolve(null);
        }, waitMs);
      }),
    ]);
  } finally {
    clearTimeout(timer);
    release.waiting -= 1;
  }
}

async function releaseConnector(
  adapter: StorageServiceAdapter,
  orgId: string,
  scope: ConnectorScope,
  logger: Logger,
): Promise<number> {
  const repo = getDocumentRepository();
  for (const prefix of scope.prefixes) {
    await adapter.deleteTree(prefix);
  }
  let undeleted = 0;
  const removeFiles = async (doc: {
    _id: string;
    documentPath?: string;
  }): Promise<void> => {
    try {
      await adapter.deleteTree(
        getDocumentRootPath(orgId, doc._id, undefined, doc.documentPath),
      );
    } catch (error) {
      undeleted += 1;
      logger.warn(
        'deleteByConnector: could not delete a tagged document outside the connector prefixes',
        {
          documentId: doc._id,
          error: error instanceof Error ? error.message : String(error),
        },
      );
    }
  };
  // Every file uploaded to a knowledge base is one of these, so one after another would take hours for a large one.
  const running = new Set<Promise<void>>();
  for await (const doc of repo.streamTaggedOutsidePrefixes(orgId, scope)) {
    const removal = removeFiles(doc).finally(() => running.delete(removal));
    running.add(removal);
    if (running.size >= RELEASE_CONCURRENCY) await Promise.race(running);
  }
  await Promise.all(running);
  if (undeleted > 0) {
    throw new ServiceUnavailableError(
      'Some connector files could not be deleted; storage documents kept for a retry',
      { connectorId: scope.connectorId, undeleted },
    );
  }
  return repo.deleteByConnector(orgId, scope);
}
