import { nanoid } from 'nanoid';

/**
 * Unique id for the `x-request-id` header: `web-<nanoid>`. Every service logs
 * this same id for the request and everything it causes. It never holds the
 * user id: the user is on the record as a salted hash, not in the id.
 */
export function generateRequestId(): string {
  return `web-${nanoid()}`;
}
