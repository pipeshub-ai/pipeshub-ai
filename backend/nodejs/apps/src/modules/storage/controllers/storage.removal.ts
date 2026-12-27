/**
 * How stored documents are removed for good, in one place for every controller that removes them: files first, rows
 * last. A row is the only record of where its files are, so a row whose files could not all be removed is kept, and the
 * call fails so the caller retries.
 */
import { StorageServiceAdapter } from '../adapter/base-storage.adapter';
import { Document } from '../types/storage.service.types';
import { ServiceUnavailableError } from '../../../libs/errors/http.errors';
import { Logger } from '../../../libs/services/logger.service';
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

/**
 * Removes a connector's files, then its rows: the trees under its prefixes, then
 * the folder of each tagged document filed elsewhere (e.g. the flat
 * records/<vrid> path). If any of those cannot be removed, every row is kept and
 * the call fails, so the caller's release stays pending and is retried. Returns
 * the number of rows removed.
 */
export async function deleteConnectorDocuments(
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
  for await (const doc of repo.streamTaggedOutsidePrefixes(orgId, scope)) {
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
  }
  if (undeleted > 0) {
    throw new ServiceUnavailableError(
      'Some connector files could not be deleted; storage documents kept for a retry',
      { connectorId: scope.connectorId, undeleted },
    );
  }
  return repo.deleteByConnector(orgId, scope);
}
