import { type ItemPinDto, type ItemPinRepository, type PinnedItem, type PinOwner, type PinsSeen } from '../../../../src/libs/repositories/item-pin';
import { roomFor } from '../../../../src/libs/repositories/item-pin/room';

type Stored = ItemPinDto & PinOwner & { place: number };

/** The item pin repository without a store. Its clock goes on by one second with each pin. */
export class MemoryPins implements ItemPinRepository {
  rows: Stored[] = [];
  private now = Date.parse('2026-05-01T10:00:00.000Z');

  private readonly of = (o: PinOwner) => (r: Stored): boolean => r.orgId === o.orgId && r.userId === o.userId;
  private readonly is = (i: PinnedItem) => (r: Stored): boolean => r.kind === i.kind && r.id === i.id;
  private take(gone: (r: Stored) => boolean): number {
    const before = this.rows.length;
    this.rows = this.rows.filter((r) => !gone(r));
    return before - this.rows.length;
  }

  async pin(owner: PinOwner, item: PinnedItem, seen: PinsSeen): Promise<ItemPinDto | 'too-many' | 'unsure'> {
    const there = (): Stored | undefined => this.rows.find((r) => this.of(owner)(r) && this.is(item)(r));
    let row = there();
    while (!row) {
      const room = roomFor(this.rows.filter(this.of(owner)).reverse(), seen);
      if (typeof room === 'string') return room;
      if ('giveUp' in room) {
        await this.unpin(owner, [room.giveUp]);
        row = there(); // another request may have pinned it meanwhile
      } else this.rows.push((row = { ...owner, kind: item.kind, id: item.id, pinnedAt: new Date((this.now += 1000)), place: room.place }));
    }
    return { kind: row.kind, id: row.id, pinnedAt: row.pinnedAt };
  }

  async list(owner: PinOwner): Promise<ItemPinDto[]> {
    return this.rows.filter(this.of(owner)).map(({ kind, id, pinnedAt }) => ({ kind, id, pinnedAt })).reverse();
  }

  async unpin(owner: PinOwner, items: readonly PinnedItem[]): Promise<number> {
    return this.take((r) => this.of(owner)(r) && items.some((i) => this.is(i)(r)));
  }

  async erasePerson(orgId: string, userId: string): Promise<number> {
    return this.take(this.of({ orgId, userId }));
  }
}
