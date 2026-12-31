// Uploads by a connected app whose limit names a folder, not the whole collection. The collection check refuses it, so
// the upload is decided on the folder, as creating a subfolder is. The connector service applies both the limit and the
// person's own rights; nothing here grants either.
import type { ConnectorServiceResponse } from '../../../libs/commands/connector_service/connector.service.command';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import { ForbiddenError } from '../../../libs/errors/http.errors';
import { CONNECTION_OUTSIDE_MESSAGE } from '../../../libs/utils/connection-limit';
import {
  executeConnectorCommand,
  handleBackendError,
} from '../../tokens_manager/utils/connector.utils';

/** A refusal because the app's limit leaves the item out, not because of the person's role. */
export const isOutsideConnectionLimit = (
  response: ConnectorServiceResponse<unknown>,
): boolean =>
  response.statusCode === 403 &&
  (response.data as { detail?: unknown } | undefined)?.detail ===
    CONNECTION_OUTSIDE_MESSAGE;

const assertAllowed = (
  response: ConnectorServiceResponse<unknown>,
  refused: string,
  operation: string,
): void => {
  if (response.statusCode >= 200 && response.statusCode < 300) return;
  // A 404 names the collection, which the limit hides: a file the limit names, sent as the folder, gets this far.
  if (response.statusCode === 404 || isOutsideConnectionLimit(response)) {
    throw new ForbiddenError(CONNECTION_OUTSIDE_MESSAGE);
  }
  if (response.statusCode === 403) throw new ForbiddenError(refused);
  throw handleBackendError(response, operation);
};

/**
 * A new upload. The folder check asks the limit, the person's write role, that the folder is a live folder of this
 * collection and that the collection is not being deleted. Without a folder the upload goes to the collection root,
 * which a limit that leaves the collection out never covers.
 */
export const assertLimitedUpload = async (
  connectorBackend: string,
  kbId: string,
  folderId: string | undefined,
  headers: Record<string, string>,
  refused: string,
): Promise<void> => {
  if (folderId === undefined || folderId === '')
    throw new ForbiddenError(CONNECTION_OUTSIDE_MESSAGE);
  const response = await executeConnectorCommand(
    `${connectorBackend}/api/v1/kb/${encodeURIComponent(kbId)}/folder/${encodeURIComponent(folderId)}/validate`,
    HttpMethod.GET,
    headers,
  );
  assertAllowed(response, refused, 'validate folder for upload');
};

/**
 * A new version of a file whose collection the record answer does not name, because the app's limit leaves it out.
 * `parentNodeId` is in that answer only when the folder above the file is inside the limit, so a limit that names just
 * the file never uploads. The check-only update then asks the limit, the person's role, the record's state and the name,
 * and saves nothing.
 */
export const assertLimitedReplace = async (
  connectorBackend: string,
  recordId: string,
  parentNodeId: string | null | undefined,
  updates: { recordName?: string },
  headers: Record<string, string>,
  refused: string,
): Promise<void> => {
  if ((parentNodeId ?? '') === '')
    throw new ForbiddenError(CONNECTION_OUTSIDE_MESSAGE);
  const response = await executeConnectorCommand(
    `${connectorBackend}/api/v1/kb/record/${encodeURIComponent(recordId)}`,
    HttpMethod.PUT,
    headers,
    { updates, checkOnly: true },
  );
  assertAllowed(response, refused, 'update record');
};
