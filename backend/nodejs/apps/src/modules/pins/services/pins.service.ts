import { setTimeout as sleep } from 'node:timers/promises';
import {
  ConflictError,
  NotFoundError,
  ServiceUnavailableError,
} from '../../../libs/errors/http.errors';
import type { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import {
  getItemPinRepository,
  MAX_PINS,
  type ItemPinDto,
  type PinnedItem,
  type PinOwner,
} from '../../../libs/repositories/item-pin';
import type { OpenItem, PinnedItemSource } from '../sources/source';

export type ShownPin = ItemPinDto & OpenItem;

/** The same for an item of somebody else, a closed one, a deleted one, a kind that does not exist and an id that is no id. */
export const ITEM_NOT_FOUND = 'There is nothing here that you can pin';
const CHECK_FAILED =
  "PipesHub couldn't check this item just now. Try again in a moment.";

/**
 * The least a list or a pin takes to answer, the same for everybody. The page waits for neither.
 */
export const ANSWER_AFTER_MS = 500;

/**
 * A person's pins, each checked with the store that owns the item whenever it is asked for.
 *
 * Whether an item they cannot open is closed or deleted is nobody's to tell them. So a pin is not touched by what becomes of its
 * item: that of a deleted one stays, as that of a closed one does, and nobody here asks which it is. All that follows, the order,
 * the limit, what an outage hides, is then the same for both. The store bounds how many there can be.
 */
export class PinsService {
  private readonly sources: ReadonlyMap<string, PinnedItemSource>;

  constructor(
    sources: readonly PinnedItemSource[],
    private readonly answerAfterMs = ANSWER_AFTER_MS,
  ) {
    this.sources = new Map(sources.map((source) => [source.kind, source]));
  }

  /**
   * The pins whose item the person can open now, the latest first. The others are left out and kept, for the day the item opens
   * again. `incomplete`: a store could not be read, whether or not they have a pin of its kind.
   */
  list(
    req: AuthenticatedUserRequest,
    person: PinOwner,
  ): Promise<{ items: ShownPin[]; incomplete: boolean }> {
    return this.inItsTime(async () => {
      const pins = await getItemPinRepository().list(person);
      const looked = await this.look(req, person, pins);
      return {
        items: pins.flatMap((pin) => {
          const item = looked.get(pin.kind)?.get(pin.id);
          return item ? [{ ...pin, ...item }] : [];
        }),
        incomplete: [...looked.values()].includes(null),
      };
    });
  }

  /** Pins an item that the person can open now. The limit counts the pins they can see, so its refusal is true to them. */
  pin(
    req: AuthenticatedUserRequest,
    person: PinOwner,
    kind: string,
    id: string,
  ): Promise<ShownPin> {
    return this.inItsTime(async () => {
      const source = this.sources.get(kind);
      if (!source?.isId(id)) throw new NotFoundError(ITEM_NOT_FOUND);
      const wanted: PinnedItem = { kind: source.kind, id };
      const pins = await getItemPinRepository().list(person);
      const looked = await this.look(req, person, [wanted, ...pins]);
      const mine = looked.get(kind);
      if (!mine) throw new ServiceUnavailableError(CHECK_FAILED);
      const item = mine.get(id);
      if (!item) throw new NotFoundError(ITEM_NOT_FOUND);
      const pin = await getItemPinRepository().pin(person, wanted, {
        hidden: pins.filter((p) => looked.get(p.kind)?.has(p.id) === false),
        unread: pins.filter((p) => !looked.get(p.kind)),
      });
      if (pin === 'unsure') throw new ServiceUnavailableError(CHECK_FAILED);
      if (pin === 'too-many')
        throw new ConflictError(
          `One person can have ${String(MAX_PINS)} pinned items. Unpin some to pin another.`,
          { reasonCode: 'too_many_pins' },
        );
      return { ...pin, ...item };
    });
  }

  /** Also for an item that is closed or gone, and for one that was never pinned: the answer does not say which. */
  async unpin(person: PinOwner, kind: string, id: string): Promise<void> {
    const source = this.sources.get(kind);
    if (source?.isId(id))
      await getItemPinRepository().unpin(person, [{ kind: source.kind, id }]);
  }

  /** What each store opens to this person of these items; null for one that could not be read. */
  private async look(
    req: AuthenticatedUserRequest,
    person: PinOwner,
    items: readonly PinnedItem[],
  ): Promise<ReadonlyMap<string, Map<string, OpenItem> | null>> {
    return new Map(
      await Promise.all(
        [...this.sources.values()].map(async (source) => {
          const ids = items.flatMap((i) =>
            i.kind === source.kind ? [i.id] : [],
          );
          return [source.kind, await source.look(req, person, ids)] as const;
        }),
      ),
    );
  }

  private async inItsTime<T>(work: () => Promise<T>): Promise<T> {
    const time = sleep(this.answerAfterMs);
    try {
      return await work();
    } finally {
      await time;
    }
  }
}
