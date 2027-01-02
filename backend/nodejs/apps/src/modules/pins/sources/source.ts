import type { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import type { PinKind, PinOwner } from '../../../libs/repositories/item-pin';

/** What the list says about an item that the person can open now. */
export interface OpenItem {
  title: string;
  /** Of a file: what it is, for its icon. */
  artifactType?: string;
  mimeType?: string;
}

/** The store that owns one kind of item. It decides; nothing about an item is remembered here. */
export interface PinnedItemSource {
  readonly kind: PinKind;
  /** Whether this can be an id of the store at all; one that cannot names nothing. */
  isId(id: string): boolean;
  /**
   * Those of `ids` that this person can open now, by the store's ordinary check; null: it could not be read. Never throws.
   *
   * An id left out is closed to them or deleted, and nothing here may say which: not the answer, not a failure that only a closed
   * item can have, not a second question. So all ids go in one question, and one that alone could not be decided is left out too.
   */
  look(
    req: AuthenticatedUserRequest,
    person: PinOwner,
    ids: readonly string[],
  ): Promise<Map<string, OpenItem> | null>;
}
