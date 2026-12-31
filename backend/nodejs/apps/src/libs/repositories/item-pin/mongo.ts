/** MongoDB implementation of the item pin repository: one document for each pin. */
import {
  ItemPin,
  type IItemPinDocument,
} from '../../../modules/pins/schema/item-pin.schema';
import { isValidId } from '../ids';
import { roomFor } from './room';
import {
  NO_PIN_PLACE_FOUND,
  PIN_TRIES,
  type ItemPinDto,
  type ItemPinRepository,
  type PinnedItem,
  type PinOwner,
  type PinsSeen,
} from './types';

const allValid = (...ids: string[]): boolean =>
  ids.every((id) => isValidId(id));

const dto = (row: IItemPinDocument): ItemPinDto => ({
  kind: row.kind,
  id: row.itemId,
  pinnedAt: row.pinnedAt,
});

const LATEST_FIRST = { pinnedAt: -1, _id: -1 } as const;

export class MongoItemPinRepository implements ItemPinRepository {
  async pin(
    { orgId, userId }: PinOwner,
    { kind, id }: PinnedItem,
    seen: PinsSeen,
  ): Promise<ItemPinDto | 'too-many' | 'unsure'> {
    if (!allValid(orgId, userId))
      throw new Error('the owner of a pin must be a valid user id');
    const mine = { orgId, userId };
    for (let left = PIN_TRIES; left > 0; left -= 1) {
      const pins = await ItemPin.find(mine)
        .sort(LATEST_FIRST)
        .lean<IItemPinDocument[]>();
      const there = pins.find((p) => p.kind === kind && p.itemId === id);
      if (there) return dto(there);
      const room = roomFor(
        pins.map((p) => ({ ...dto(p), place: p.place })),
        seen,
      );
      if (typeof room === 'string') return room;
      if ('giveUp' in room) {
        await this.unpin(mine, [room.giveUp]);
        continue;
      }
      try {
        const made = await ItemPin.create({
          ...mine,
          kind,
          itemId: id,
          pinnedAt: new Date(),
          place: room.place,
        });
        return dto(made.toObject<IItemPinDocument>());
      } catch (error) {
        // the item was pinned in another tab, or the place taken, since they were looked for
        if ((error as { code?: unknown }).code !== 11000) throw error;
      }
    }
    throw new Error(NO_PIN_PLACE_FOUND);
  }

  async list({ orgId, userId }: PinOwner): Promise<ItemPinDto[]> {
    if (!allValid(orgId, userId)) return [];
    const rows = await ItemPin.find({ orgId, userId })
      .sort(LATEST_FIRST)
      .lean<IItemPinDocument[]>();
    return rows.map(dto);
  }

  async unpin(
    { orgId, userId }: PinOwner,
    items: readonly PinnedItem[],
  ): Promise<number> {
    if (!allValid(orgId, userId) || items.length === 0) return 0;
    const { deletedCount } = await ItemPin.deleteMany({
      orgId,
      userId,
      $or: items.map(({ kind, id }) => ({ kind, itemId: id })),
    });
    return deletedCount;
  }

  async erasePerson(orgId: string, userId: string): Promise<number> {
    if (!allValid(orgId, userId)) return 0;
    return (await ItemPin.deleteMany({ orgId, userId })).deletedCount;
  }
}
