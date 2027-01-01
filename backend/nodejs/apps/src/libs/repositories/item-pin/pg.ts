/** PostgreSQL implementation of the item pin repository (`DOC_STORE=postgres`). Row-level security holds every statement to the organisation. */
import { createHash } from 'node:crypto';
import { registerLockKey } from '../../db';
import type { Importable, ImportStats, NeutralDoc } from '../import';
import { kernelTx } from '../pg';
import {
  assertOrg,
  inUnit,
  newObjectId,
  oidOf,
  type KernelTx,
} from '../pg-util';
import type { Tx } from '../uow';
import { importItemPinDocs } from './pg-import';
import { roomFor } from './room';
import {
  NO_PIN_PLACE_FOUND,
  PIN_TRIES,
  type ItemPinDto,
  type ItemPinRepository,
  type PinKind,
  type PinnedItem,
  type PinOwner,
  type PinsSeen,
} from './types';

/** One lock for each person: whoever pins for them reads what they have only once it is held, and keeps it until the pin is there. */
const PERSON_LOCK = registerLockKey('item_pins_person', 7406);

const lockOf = ({ orgId, userId }: PinOwner): number =>
  createHash('md5').update(`${orgId}/${userId}`).digest().readInt32BE(0);

interface Row {
  kind: PinKind;
  item_id: string;
  pinned_at: Date;
  place: number;
}

const dto = (row: Row): ItemPinDto => ({
  kind: row.kind,
  id: row.item_id,
  pinnedAt: row.pinned_at,
});

export class PgItemPinRepository implements ItemPinRepository, Importable {
  /** The migration copy: see ./pg-import. */
  importBatch(
    collection: string,
    docs: NeutralDoc[],
    tx: Tx,
  ): Promise<ImportStats> {
    return importItemPinDocs(kernelTx(tx), collection, docs);
  }

  async pin(
    owner: PinOwner,
    { kind, id }: PinnedItem,
    seen: PinsSeen,
  ): Promise<ItemPinDto | 'too-many' | 'unsure'> {
    const me = oidOf(owner.userId);
    if (!me) throw new Error('the owner of a pin must be a valid user id');
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, owner.orgId);
      await k.advisoryXactLock(PERSON_LOCK, lockOf(owner));
      for (let left = PIN_TRIES; left > 0; left -= 1) {
        const pins = await pinsOf(k, me);
        const there = pins.find((p) => p.kind === kind && p.item_id === id);
        if (there) return dto(there);
        const room = roomFor(
          pins.map((p) => ({ ...dto(p), place: p.place })),
          seen,
        );
        if (typeof room === 'string') return room;
        if ('giveUp' in room) {
          await takeOff(k, me, [room.giveUp]);
          continue;
        }
        // The index has the last word on a place, for a row that was not written here.
        const made = await k.query<Row>(
          `/* pipeshub:pins.pin */ INSERT INTO dashboards.item_pins (org_id, id, user_id, kind, item_id, pinned_at, place)
             VALUES ($1, $2, $3, $4, $5, $6::timestamptz, $7) ON CONFLICT DO NOTHING RETURNING kind, item_id, pinned_at, place`,
          [k.orgId, newObjectId(), me, kind, id, new Date(), room.place],
        );
        if (made.rows[0]) return dto(made.rows[0]);
      }
      throw new Error(NO_PIN_PLACE_FOUND);
    });
  }

  async list(owner: PinOwner): Promise<ItemPinDto[]> {
    return forPerson(owner, false, [], async (k, me) =>
      (await pinsOf(k, me)).map(dto),
    );
  }

  async unpin(owner: PinOwner, items: readonly PinnedItem[]): Promise<number> {
    if (items.length === 0) return 0;
    return forPerson(owner, true, 0, (k, me) => takeOff(k, me, items));
  }

  async erasePerson(orgId: string, userId: string): Promise<number> {
    return forPerson({ orgId, userId }, true, 0, async (k, me) => {
      const { rowCount } = await k.query(
        '/* pipeshub:pins.erase_person */ DELETE FROM dashboards.item_pins WHERE org_id = $1 AND user_id = $2',
        [k.orgId, me],
      );
      return rowCount ?? 0;
    });
  }
}

/** The latest first. */
async function pinsOf(k: KernelTx, me: string): Promise<Row[]> {
  const { rows } = await k.query<Row>(
    `/* pipeshub:pins.list */ SELECT kind, item_id, pinned_at, place FROM dashboards.item_pins
       WHERE org_id = $1 AND user_id = $2 ORDER BY pinned_at DESC, id DESC`,
    [k.orgId, me],
  );
  return rows;
}

async function takeOff(
  k: KernelTx,
  me: string,
  items: readonly PinnedItem[],
): Promise<number> {
  const { rowCount } = await k.query(
    `/* pipeshub:pins.unpin */ DELETE FROM dashboards.item_pins
       WHERE org_id = $1 AND user_id = $2 AND (kind, item_id) IN (SELECT * FROM unnest($3::text[], $4::text[]))`,
    [k.orgId, me, items.map((i) => i.kind), items.map((i) => i.id)],
  );
  return rowCount ?? 0;
}

/** Runs `fn` in the person's organisation; `none` when an id is no id. */
async function forPerson<T>(
  { orgId, userId }: PinOwner,
  write: boolean,
  none: T,
  fn: (k: KernelTx, me: string) => Promise<T>,
): Promise<T> {
  const me = oidOf(userId);
  if (!me || !oidOf(orgId)) return none;
  return inUnit(undefined, { write }, (k) => {
    assertOrg(k, orgId);
    return fn(k, me);
  });
}
