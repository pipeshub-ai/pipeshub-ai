/**
 * Item pin repository: what a person keeps within reach. A pin is that person's own: every query names them, and nothing says to
 * anybody else that it is there. It holds the item's id and no word about it, so a pin tells nothing once the item is closed.
 */

/** Which store owns the item. An id means something only together with its kind. */
export const PIN_KINDS = ['dashboard', 'artifact'] as const;
export type PinKind = (typeof PIN_KINDS)[number];

/**
 * A person who can see this many of their pins cannot add another. More can show up again later, when closed items open. On MongoDB,
 * which takes no lock for it, two pins made in the moment in which a third is taken off can come to one more.
 */
export const MAX_PINS = 100;
/**
 * All the pins of a person, those included whose item they cannot open now: each takes one of so many places, held by an index. Every
 * one is checked each time the list is read, so their number has a bound; at it the oldest hidden pin makes room, and nobody is told.
 * The connectors service takes this many files in one question, and the one being pinned beside them (`MAX_PINNED_ASKED` in
 * artifacts_router.py): raise both together.
 */
export const MAX_KEPT_PINS = 200;
/** Of several pins made at once one gets each place, and the others look again. */
export const PIN_TRIES = MAX_KEPT_PINS + 1;
export const NO_PIN_PLACE_FOUND =
  'other pins of the same person kept taking the place of this one';

export interface PinnedItem {
  kind: PinKind;
  /** As its own store names it. */
  id: string;
}

/** A person in their organisation, as the session names them; never ids a client sent. */
export interface PinOwner {
  orgId: string;
  userId: string;
}

export interface ItemPinDto extends PinnedItem {
  pinnedAt: Date;
}

/** What a person's pins were a moment before another is added. A pin in neither list is one they can see. */
export interface PinsSeen {
  /** The item is closed to them or deleted; nobody knows which. */
  hidden: readonly PinnedItem[];
  /** The store of the item could not be read. */
  unread: readonly PinnedItem[];
}

export interface ItemPinRepository {
  /**
   * The caller checks first that the person can open the item. One that is pinned already stays as it was, also at the limit.
   * `too-many`: they see `MAX_PINS`; `unsure`: they may, but not all could be read. `room.ts` decides.
   */
  pin(
    owner: PinOwner,
    item: PinnedItem,
    seen: PinsSeen,
  ): Promise<ItemPinDto | 'too-many' | 'unsure'>;

  /** All of the person's pins, the latest first. */
  list(owner: PinOwner): Promise<ItemPinDto[]>;

  /** Takes these off the person's own list. The number that were on it. */
  unpin(owner: PinOwner, items: readonly PinnedItem[]): Promise<number>;

  /**
   * Every pin of this person: a pin names nobody but its owner, so one statement finds them all. A request that was let in before the
   * account was removed could still write after it, but the purge waits for the grace days, and each request reads the account again.
   * The number of pins.
   */
  erasePerson(orgId: string, userId: string): Promise<number>;
}
