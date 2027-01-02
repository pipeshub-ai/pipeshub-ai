/** Contract every ItemPinRepository must meet. Store-neutral: the store under test supplies the repository, fresh ids and a look at what is stored. */
import { expect } from 'chai';
import { MAX_KEPT_PINS, MAX_PINS, PIN_KINDS, type ItemPinDto, type ItemPinRepository, type PinnedItem, type PinOwner, type PinsSeen } from '../../../src/libs/repositories/item-pin';

/**
 * Every place of a stored pin, and whether a person's id can be there. The suite compares the list with the store's own
 * description of itself, so a new column fails here until somebody says what it holds; one that can hold a person's id belongs in
 * `erasePerson` of both stores.
 */
export const PIN_COLUMNS: Readonly<Record<string, 'person' | 'no person'>> = {
  id: 'no person',
  org: 'no person',
  user: 'person',
  kind: 'no person',
  itemId: 'no person',
  pinnedAt: 'no person',
  place: 'no person',
};

export interface ItemPinFixture {
  repo: ItemPinRepository;
  newId(): string;
  /** Every column or path the store has for a pin, under the names of `PIN_COLUMNS`. */
  columns(): Promise<string[]>;
  /** What is stored for the organisation, read past the repository, under the same names. */
  stored(orgId: string): Promise<Record<string, unknown>[]>;
}

export function describeItemPinContract(fx: () => ItemPinFixture): void {
  describe('item pin repository contract', () => {
    let repo: ItemPinRepository;
    let orgId: string;
    let ada: PinOwner;
    let bob: PinOwner;

    const dashboard = (): PinnedItem => ({ kind: 'dashboard', id: fx().newId() });
    const file = (id = `0b6f7d0e-5d0c-4f1c-9a53-${fx().newId().slice(12)}`): PinnedItem => ({ kind: 'artifact', id });
    const seeing = (hidden: PinnedItem[] = [], unread: PinnedItem[] = []): PinsSeen => ({ hidden, unread });
    const pin = async (owner: PinOwner, item: PinnedItem, seen = seeing()): Promise<ItemPinDto> => {
      const made = await repo.pin(owner, item, seen);
      if (typeof made === 'string') throw new Error(made);
      return made;
    };
    const files = (n: number, name = 'file'): PinnedItem[] => Array.from({ length: n }, (_, i) => file(`${name}-${String(i)}`));
    const itemsOf = async (owner: PinOwner): Promise<PinnedItem[]> => (await repo.list(owner)).map(({ kind, id }) => ({ kind, id }));
    const tick = (): Promise<void> => new Promise((r) => setTimeout(r, 5));

    beforeEach(() => {
      repo = fx().repo;
      orgId = fx().newId();
      [ada, bob] = [{ orgId, userId: fx().newId() }, { orgId, userId: fx().newId() }];
    });

    it('keeps the kind, the id and the time, and lists the latest first', async () => {
      const items = [dashboard(), file(), dashboard()];
      const made: ItemPinDto[] = [];
      for (const item of items) {
        made.push(await pin(ada, item));
        await tick();
      }
      expect(made[0]).to.have.all.keys('kind', 'id', 'pinnedAt');
      expect(made[0]?.pinnedAt).to.be.instanceOf(Date);
      expect(await repo.list(ada)).to.deep.equal([...made].reverse());
    });

    it('an item pinned again, also many times at once, is one pin with its first time', async () => {
      const item = file();
      const first = await pin(ada, item);
      await tick();
      expect(await pin(ada, item)).to.deep.equal(first);
      const other = dashboard();
      const at = await Promise.all(Array.from({ length: 8 }, () => pin(ada, other)));
      expect(new Set(at.map((p) => p.pinnedAt.getTime())).size).to.equal(1);
      expect(await itemsOf(ada)).to.deep.equal([other, item]);
    });

    it('the same id of another kind is another item', async () => {
      const id = fx().newId();
      await pin(ada, { kind: 'dashboard', id });
      await tick();
      await pin(ada, { kind: 'artifact', id });
      expect(await repo.unpin(ada, [{ kind: 'dashboard', id }])).to.equal(1);
      expect(await itemsOf(ada)).to.deep.equal([{ kind: 'artifact', id }]);
    });

    it("is the person's own: nobody else sees it, takes it off or keeps it", async () => {
      const item = dashboard();
      await pin(ada, item);
      const elsewhere = { orgId: fx().newId(), userId: ada.userId };
      for (const other of [bob, elsewhere, { orgId, userId: '' }, { orgId, userId: 'nobody' }, { orgId: 'none', userId: ada.userId }]) {
        expect(await repo.list(other)).to.deep.equal([]);
        expect(await repo.unpin(other, [item])).to.equal(0);
        expect(await repo.erasePerson(other.orgId, other.userId)).to.equal(0);
      }
      const his = await pin(bob, item);
      expect(await repo.unpin(ada, [item])).to.equal(1);
      expect(await repo.list(bob)).to.deep.equal([his]);
    });

    it('takes off the items named and no other; one that is not pinned counts for nothing', async () => {
      const [a, b, c] = [dashboard(), file(), file()];
      for (const item of [a, b, c]) await pin(ada, item);
      expect(await repo.unpin(ada, [])).to.equal(0);
      expect(await repo.unpin(ada, [a, c, dashboard()])).to.equal(2);
      expect(await repo.unpin(ada, [a])).to.equal(0);
      expect(await itemsOf(ada)).to.deep.equal([b]);
    });

    it(`lets a person see ${String(MAX_PINS)}, and says so at one more; what is pinned stays pinned`, async () => {
      const items = files(MAX_PINS);
      for (const item of items) await pin(ada, item);
      expect(await repo.pin(ada, file(), seeing())).to.equal('too-many');
      expect(await repo.pin(ada, items[0]!, seeing())).to.include({ id: 'file-0' });
      expect(await repo.list(ada)).to.have.length(MAX_PINS);
      await pin(bob, file());
      await repo.unpin(ada, [items[0]!]);
      expect(await repo.pin(ada, file('one-more'), seeing())).to.include({ id: 'one-more' });
    });

    it('counts no pin that is hidden, and cannot say while too many could not be read', async () => {
      const items = files(MAX_PINS);
      for (const item of items) await pin(ada, item);
      expect(await repo.pin(ada, file('n1'), seeing([], [items[3]!]))).to.equal('unsure');
      expect(await repo.pin(ada, file('n1'), seeing([items[3]!], [items[4]!]))).to.include({ id: 'n1' });
      // 99 of the first and n1 can be seen or may be
      expect(await repo.pin(ada, file('n2'), seeing([items[3]!], [items[4]!]))).to.equal('unsure');
      expect(await repo.pin(ada, file('n2'), seeing([items[3]!]))).to.equal('too-many');
      expect(await repo.list(ada)).to.have.length(MAX_PINS + 1);
    });

    it(`however many are pinned at once, the person sees no more than ${String(MAX_PINS)} of them`, async () => {
      const hidden = files(4, 'hidden');
      for (const item of [...hidden, ...files(MAX_PINS - 3)]) await pin(ada, item, seeing(hidden));
      const at = await Promise.all(files(30, 'burst').map((item) => repo.pin(ada, item, seeing(hidden))));
      expect(at.filter((a) => typeof a !== 'string')).to.have.length(3);
      expect(at.filter((a) => a === 'too-many')).to.have.length(27);
      expect(await fx().stored(orgId)).to.have.length(MAX_PINS + 4);
    }).timeout(60_000);

    it(`keeps ${String(MAX_KEPT_PINS)} in all: then the oldest hidden one makes room, also for many at once, and no other`, async () => {
      const [hidden, open] = [files(MAX_KEPT_PINS - 50, 'hidden'), files(50, 'open')];
      for (const [i, item] of hidden.entries()) {
        await pin(ada, item, seeing(hidden));
        if (i < 5) await tick();
      }
      for (const item of open) await pin(ada, item, seeing(hidden));
      expect(await repo.pin(ada, open[7]!, seeing(hidden)), 'pinned already').to.include({ id: 'open-7' });
      expect(await fx().stored(orgId)).to.have.length(MAX_KEPT_PINS);
      await Promise.all(files(4, 'new').map((item) => pin(ada, item, seeing(hidden))));
      const ids = (await itemsOf(ada)).map((i) => i.id);
      expect(ids).to.have.length(MAX_KEPT_PINS).and.include.members([...open, ...files(4, 'new'), ...hidden.slice(4)].map((i) => i.id));
      expect(new Set((await fx().stored(orgId)).map((row) => row.place)).size, 'each in a place of its own').to.equal(MAX_KEPT_PINS);
    }).timeout(60_000);

    it('at the limit a pin that cannot be kept takes no place from another', async () => {
      const hidden = files(MAX_KEPT_PINS, 'hidden');
      for (const item of hidden) await pin(ada, item, seeing(hidden));
      const before = await repo.list(ada);
      const error = await repo.pin(ada, file('x'.repeat(129)), seeing(hidden)).catch((e: unknown) => e);
      expect(error).to.be.instanceOf(Error);
      expect(await repo.list(ada)).to.deep.equal(before);
    }).timeout(60_000);

    it('at the limit one item pinned many times at once takes the place of one', async () => {
      const hidden = files(MAX_KEPT_PINS, 'hidden');
      for (const item of hidden) await pin(ada, item, seeing(hidden));
      await Promise.all(Array.from({ length: 6 }, () => pin(ada, file('new'), seeing(hidden))));
      const ids = (await itemsOf(ada)).map((i) => i.id);
      expect(ids).to.have.length(MAX_KEPT_PINS).and.include('new');
    }).timeout(60_000);

    it('leaves the id of an erased person nowhere, and what others have as it was', async () => {
      for (const item of [dashboard(), file()]) await pin(ada, item);
      await pin(bob, dashboard());
      expect(JSON.stringify(await fx().stored(orgId))).to.contain(ada.userId);
      const his = await repo.list(bob);
      expect(await repo.erasePerson(orgId, ada.userId)).to.equal(2);
      expect(JSON.stringify(await fx().stored(orgId))).to.not.contain(ada.userId);
      expect(await repo.erasePerson(orgId, ada.userId)).to.equal(0);
      expect(await repo.list(bob)).to.deep.equal(his);
    });

    it("the table of columns is the store's own, and holds no word about an item", async () => {
      for (const kind of PIN_KINDS) await pin(ada, { kind, id: fx().newId() });
      expect([...new Set(await fx().columns())].sort()).to.deep.equal(Object.keys(PIN_COLUMNS).sort());
      const people = Object.keys(PIN_COLUMNS).filter((c) => PIN_COLUMNS[c] === 'person');
      for (const row of await fx().stored(orgId))
        expect(Object.keys(row).filter((c) => JSON.stringify(row[c]).includes(ada.userId))).to.deep.equal(people);
    });
  });
}
