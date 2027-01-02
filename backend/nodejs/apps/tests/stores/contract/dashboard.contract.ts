/**
 * Contract every DashboardRepository must meet. Store-neutral: the store under test supplies the repository, fresh ids and a
 * look at what is really stored.
 */
import { expect } from 'chai';
import { DefinitionRefused, MAX_BYTES } from '../../../src/modules/dashboards/contract/reader';
import { canonicalJsonBytes } from '../../../src/libs/utils/canonical-json';
import {
  KEPT_HAND_OVERS,
  KEPT_VERSIONS,
  MAX_DASHBOARDS,
  MAX_SHARES,
  STEP_SIZE,
  type DashboardDto,
  type DashboardPerson,
  type DashboardRepository,
  type Unconfirmed,
} from '../../../src/libs/repositories/dashboard';

/**
 * Every place of a stored dashboard, and whether a person's id can be there. The suite compares the list with the store's own
 * description of itself, so a new column fails here until somebody says what it holds; one that can hold a person's id belongs in
 * `erasePerson` of both stores, and in the dashboards the erase test makes.
 */
export const COLUMNS: Readonly<Record<string, 'person' | 'no person'>> = {
  id: 'no person',
  org: 'no person',
  owner: 'person',
  version: 'no person',
  shareRevision: 'no person',
  nextTile: 'no person',
  // names people of the connected sources by their own keys, never an account of the organisation
  definition: 'no person',
  savedBy: 'person',
  savedAt: 'no person',
  place: 'no person',
  sharesChangedAt: 'no person',
  sharingStoppedBy: 'person',
  sharingStoppedAt: 'no person',
  repeatKey: 'no person',
  repeatDigest: 'no person',
  createdAt: 'no person',
  'versions.version': 'no person',
  'versions.definition': 'no person',
  'versions.savedBy': 'person',
  'versions.savedAt': 'no person',
  'shares.principalType': 'no person',
  'shares.principalId': 'person',
  'shares.sharedBy': 'person',
  'shares.sharedAt': 'no person',
  'shares.shareId': 'no person',
  'handOvers.userId': 'person',
  'handOvers.at': 'no person',
};

export interface DashboardFixture {
  repo: DashboardRepository;
  newId(): string;
  /** Every column or path the store has for a dashboard, under the names of `COLUMNS`. */
  columns(): Promise<string[]>;
  /** What is stored for the organisation, read past the repository: each dashboard as an object with the names of `COLUMNS`. */
  stored(orgId: string): Promise<Record<string, unknown>[]>;
  /** The bytes the store answers while `fn` runs. */
  bytesRead(fn: () => Promise<unknown>): Promise<number>;
  /** Replaces a stored definition by something the application never wrote. */
  overwriteDefinition(orgId: string, id: string, definition: unknown): Promise<void>;
  /** Runs `fn` and ends its connection to the store right after its first write; returns once the store answers again. */
  dieAfterFirstWrite(fn: () => Promise<unknown>): Promise<void>;
}

type Json = Record<string, unknown>;

export const tile = (title: string, id?: string, query = 'open'): Json => ({
  ...(id === undefined ? {} : { id }),
  type: 'number',
  title,
  width: 'third',
  query,
});

export const definition = (title: string, tiles: Json[] = [tile('Open')], where: Json[] = [{ field: 'record_type', in: ['TICKET'] }]): Json => ({
  schemaVersion: 1,
  title,
  layout: 'grid',
  timezone: 'viewer',
  weekStartsOn: 'monday',
  refreshSeconds: 300,
  queries: { open: { where } },
  tiles,
});

/** A definition close to the largest that is stored. */
export const largeDefinition = (title: string): Json => {
  const words = (query: number): string[] => Array.from({ length: 100 }, (_, i) => `${String(query)}-${String(i)}-`.padEnd(50, 'x'));
  return {
    ...definition(title, Array.from({ length: 12 }, (_, i) => tile(`Tile ${String(i)}`, undefined, `q${String(i)}`))),
    queries: Object.fromEntries(Array.from({ length: 12 }, (_, i) => [`q${String(i)}`, { where: [{ field: 'labels', in: words(i) }] }])),
  };
};

/** The places of `COLUMNS` in which a stored dashboard holds this text. */
function placesOf(dashboards: Record<string, unknown>[], text: string): string[] {
  const places = new Set<string>();
  for (const d of dashboards)
    for (const [name, value] of Object.entries(d))
      for (const [inner, found] of Array.isArray(value) ? value.flatMap((v) => Object.entries(v as Json)) : [['', value] as const])
        if (JSON.stringify(found ?? null).includes(text)) places.add(inner ? `${name}.${inner}` : name);
  return [...places].sort();
}

export function describeDashboardContract(fx: () => DashboardFixture): void {
  describe('dashboard repository contract', () => {
    let repo: DashboardRepository;
    let orgId: string;
    let ada: DashboardPerson;
    let bob: DashboardPerson;
    let eve: DashboardPerson;

    const someone = (): DashboardPerson => ({ orgId, userId: fx().newId() });
    const user = (p: DashboardPerson): { type: 'user'; id: string } => ({ type: 'user', id: p.userId });
    const readBy = (...people: DashboardPerson[]): { readBy: string[] } => ({ readBy: people.map((p) => p.userId) });
    const make = async (owner = ada, title = 'My tickets', repeatKey?: string): Promise<DashboardDto> => {
      const made = await repo.create({ owner, definition: definition(title), repeatKey });
      if (typeof made === 'string') throw new Error(made);
      return made;
    };
    const dashboardOf = (answer: DashboardDto | Unconfirmed | string | null): DashboardDto => {
      if (answer === null || typeof answer === 'string' || 'unconfirmed' in answer) throw new Error(`no dashboard, but ${JSON.stringify(answer)}`);
      return answer;
    };
    const save = async (d: DashboardDto, owner: DashboardPerson, title: string): Promise<DashboardDto> =>
      dashboardOf(await repo.saveVersion(owner, d._id, d, definition(title), true));
    const share = async (d: DashboardDto, owner: DashboardPerson, ...others: DashboardPerson[]): Promise<DashboardDto> =>
      dashboardOf(await repo.setShares(owner, d._id, d, { add: others.map(user) }));
    const open = async (viewer: DashboardPerson, id: string): Promise<DashboardDto | null> => {
      const found = await repo.findOpenable(viewer, id);
      return found?.relation === 'owner' ? found.dashboard : null;
    };
    const titles = async (viewer: DashboardPerson): Promise<string[]> => (await repo.list(viewer, { skip: 0, limit: 100 })).rows.map((r) => r.title);
    const versions = async (owner: DashboardPerson, id: string): Promise<number[]> => (await repo.history(owner, id)).map((v) => v.version);
    const readersOf = (d: DashboardDto | null | undefined): string[] => (d?.shares ?? []).map((s) => s.principal.id);
    const refusal = async (run: Promise<unknown>): Promise<unknown> =>
      run.then(
        () => 'not refused',
        (e: unknown) => (e instanceof DefinitionRefused ? e.refusal : e),
      );
    const tick = (): Promise<void> => new Promise((r) => setTimeout(r, 5));

    beforeEach(() => {
      repo = fx().repo;
      orgId = fx().newId();
      [ada, bob, eve] = [someone(), someone(), someone()];
    });

    describe('what is kept', () => {
      it('creates version 1 with the documented shape', async () => {
        const d = await make();
        expect(d).to.include({ orgId, ownerUserId: ada.userId, version: 1, shareRevision: 0, savedBy: ada.userId });
        expect(Object.keys(d).sort()).to.deep.equal(
          ['_id', 'createdAt', 'definition', 'orgId', 'ownedSince', 'ownerUserId', 'savedAt', 'savedBy', 'shareRevision', 'shares', 'sharingStopped', 'version'],
        );
        expect(d._id).to.match(/^[0-9a-f]{24}$/);
        expect(d.savedAt).to.be.instanceOf(Date);
        expect(d.createdAt.getTime()).to.equal(d.savedAt.getTime());
        expect(d.definition?.data).to.deep.equal(definition('My tickets', [tile('Open', 't1')]));
        expect(d.definition?.unsupported.size).to.equal(0);
        expect(await open(ada, d._id)).to.deep.equal(d);
      });

      it('keeps every word as it is: dollar signs, dots, numbers and other scripts', async () => {
        const words = ['$title', '$$NOW', '$literal', 'a.b.$c', 'नमस्ते 🚀', '{"$gt": 0}'];
        const where = [{ field: 'labels', in: words }, { field: 'points', from: 0.5, to: 8 }];
        const mine = (title: string): Json => ({ ...definition(title, [tile('$version', undefined, 'constructor')]), queries: { constructor: { where } } });
        const made = dashboardOf(await repo.create({ owner: ada, definition: mine('$title') }));
        const saved = dashboardOf(await repo.saveVersion(ada, made._id, made, mine('$definition.title')));
        for (const [d, title] of [[made, '$title'], [saved, '$definition.title']] as const) {
          expect(d.definition?.data.title).to.equal(title);
          expect(d.definition?.data.queries.constructor).to.deep.equal({ where });
          expect(d.definition?.data.tiles[0]?.title).to.equal('$version');
        }
        expect(await open(ada, made._id)).to.deep.equal(saved);
        expect((await repo.history(ada, made._id)).map((v) => v.title)).to.deep.equal(['$definition.title', '$title']);
        expect(await titles(ada)).to.deep.equal(['$definition.title']);
      });

      it('a save replaces the definition whole: a query that is gone is gone', async () => {
        const where = [{ field: 'record_type', in: ['TICKET'] }];
        const two = { ...definition('Two', [tile('A', undefined, 'a'), tile('B', undefined, 'b')]), queries: { a: { where }, b: { where } } };
        const d = dashboardOf(await repo.create({ owner: ada, definition: two }));
        const saved = dashboardOf(await repo.saveVersion(ada, d._id, d, { ...two, tiles: [tile('A', 't1', 'a')], queries: { a: { where } } }));
        expect(Object.keys(saved.definition?.data.queries ?? {})).to.deep.equal(['a']);
      });

      it('refuses a definition that breaks the contract, and stores nothing', async () => {
        expect(await refusal(repo.create({ owner: ada, definition: { ...definition('x'), color: 'red' } }))).to.include({ code: 'unknown_part' });
        expect(await refusal(repo.create({ owner: ada, definition: 'nothing' }))).to.include({ code: 'wrong_value' });
        // PostgreSQL has no character 0 in its text
        expect(await refusal(repo.create({ owner: ada, definition: definition(`a${String.fromCharCode(0)}b`) }))).to.include({ path: 'title' });
        expect((await repo.list(ada, { skip: 0, limit: 10 })).total).to.equal(0);
        const d = await make();
        expect(await refusal(repo.saveVersion(ada, d._id, d, { ...definition('x'), tiles: [] }))).to.have.property('code');
        expect(await open(ada, d._id)).to.deep.equal(d);
      });

      it('answers a stored definition it cannot read without one, and still names, changes and deletes the dashboard', async () => {
        const d = await make();
        await fx().overwriteDefinition(orgId, d._id, { ...definition('From the future', [tile('Open', 't1')]), schemaVersion: 2 });
        expect(await open(ada, d._id)).to.include({ _id: d._id, definition: null });
        expect(await titles(ada)).to.deep.equal(['From the future']);
        const kept = { definition: null };
        expect(await repo.findVersion(ada, d._id, 1), 'there, and not readable').to.deep.equal(kept);
        expect((await save(d, ada, 'Readable')).definition?.data.title).to.equal('Readable');
        expect(await repo.findVersion(ada, d._id, 1), 'and as an earlier one').to.deep.equal(kept);
        expect([await repo.findVersion(ada, d._id, 3), await repo.findVersion(eve, d._id, 1)], 'not kept, not theirs').to.deep.equal([null, null]);
        expect(await repo.remove(ada, d._id)).to.equal(true);
      });

      it('shows a stored tile it does not know as unsupported, and the rest', async () => {
        const d = await make();
        await fx().overwriteDefinition(orgId, d._id, definition('Mixed', [tile('Open', 't1'), { ...tile('Odd', 't2'), type: 'hologram' }]));
        const read = (await open(ada, d._id))?.definition;
        expect([...(read?.unsupported.keys() ?? [])]).to.deep.equal(['t2']);
        expect(read?.data.tiles.map((t) => t.title)).to.deep.equal(['Open', undefined]);
      });
    });

    describe('tile ids', () => {
      const idsOf = (d: DashboardDto): string[] => (d.definition?.data.tiles ?? []).map((t) => t.id);

      it('are given by the store and never given twice', async () => {
        let d = dashboardOf(await repo.create({ owner: ada, definition: definition('x', [tile('A'), tile('B')]) }));
        expect(idsOf(d)).to.deep.equal(['t1', 't2']);
        d = dashboardOf(await repo.saveVersion(ada, d._id, d, definition('x', [tile('C'), tile('A', 't1')])));
        expect(idsOf(d)).to.deep.equal(['t3', 't1']);
        // t3 goes, and its number is not given again
        d = dashboardOf(await repo.saveVersion(ada, d._id, d, definition('x', [tile('A', 't1'), tile('D')])));
        expect(idsOf(d)).to.deep.equal(['t1', 't4']);
        // one that was given out before may come back, as a restored version brings it
        d = dashboardOf(await repo.saveVersion(ada, d._id, d, definition('x', [tile('C', 't3')])));
        expect(idsOf(d)).to.deep.equal(['t3']);
      });

      it('that were never given out are refused, on a new dashboard all of them', async () => {
        expect(await refusal(repo.create({ owner: ada, definition: definition('x', [tile('A', 't1')]) }))).to.deep.equal({ code: 'unknown_tile_id', path: 'tiles[0].id' });
        const d = await make();
        expect(await refusal(repo.saveVersion(ada, d._id, d, definition('x', [tile('A', 't1'), tile('B', 't2')])))).to.deep.equal({ code: 'unknown_tile_id', path: 'tiles[1].id' });
        expect(await refusal(repo.saveVersion(ada, d._id, d, definition('x', [tile('A', 't1'), tile('B', 't1')])))).to.include({ code: 'repeated' });
        expect(await open(ada, d._id)).to.deep.equal(d);
      });
    });

    describe('whose it is', () => {
      /** Every call that names one dashboard, as somebody who may not have it. */
      const asked = async (who: DashboardPerson, id: string): Promise<unknown[]> => [
        await repo.findOpenable(who, id),
        await repo.saveVersion(who, id, { version: 1, shareRevision: 0 }, definition('stolen')),
        await repo.saveVersion(who, id, { version: 9, shareRevision: 9 }, definition('stolen')),
        await repo.setShares(who, id, { version: 1, shareRevision: 0 }, { add: [user(who)] }),
        await repo.history(who, id),
        await repo.findVersion(who, id, 1),
        await repo.remove(who, id),
      ];

      it('another person, another organisation, a missing id and no id at all get one answer, and change nothing', async () => {
        const d = await make();
        const missing = await asked(ada, fx().newId());
        expect(missing).to.deep.equal([null, null, null, null, [], null, false]);
        expect(await asked(bob, d._id), 'another person').to.deep.equal(missing);
        expect(await asked({ orgId: fx().newId(), userId: ada.userId }, d._id), 'the same person in another organisation').to.deep.equal(missing);
        expect(await asked(ada, 'nope'), 'no id').to.deep.equal(missing);
        expect(await asked({ orgId, userId: 'nobody' }, d._id), 'no person').to.deep.equal(missing);
        expect(await open(ada, d._id)).to.deep.equal(d);
      });

      it('of many ids, gives the summaries of exactly those that would open', async () => {
        const [mine, second, his, gone] = [await make(ada, 'Mine'), await make(ada, 'Second'), await make(bob, 'His'), await make(ada, 'Gone')];
        const shared = await share(his, bob, ada, eve);
        await repo.remove(ada, gone._id);
        const all = [mine._id, second._id, shared._id, gone._id, fx().newId(), 'nope'];
        const elsewhere = { orgId: fx().newId(), userId: ada.userId };
        for (const viewer of [ada, bob, eve, elsewhere, { orgId, userId: 'nobody' }, { orgId: 'none', userId: ada.userId }]) {
          const opens = await Promise.all(all.map((id) => open(viewer, id)));
          const found = await repo.findOpenableSummaries(viewer, all);
          expect(found.map((d) => d._id).sort()).to.deep.equal(opens.flatMap((d) => (d ? [d._id] : [])).sort());
        }
        const [summary] = await repo.findOpenableSummaries(ada, [second._id]);
        expect(summary).to.deep.equal((await repo.list(ada, { skip: 0, limit: 10, search: 'Second' })).rows[0]);
        expect(await repo.findOpenableSummaries(ada, [])).to.deep.equal([]);
      });

      it('somebody it is shared with cannot change it, nor see it where nobody says what stands for them', async () => {
        const d = await share(await make(), ada, bob);
        expect(await open(bob, d._id)).to.equal(null);
        expect(await repo.saveVersion(bob, d._id, d, definition('x'))).to.equal(null);
        expect(await repo.setShares(bob, d._id, d, { remove: [user(bob)] })).to.equal(null);
        expect(await repo.remove(bob, d._id)).to.equal(false);
        expect(await repo.list(bob, { skip: 0, limit: 10 })).to.deep.equal({ rows: [], total: 0 });
      });

      it('lists only the own ones, last saved first, in pages', async () => {
        const a = await make(ada, 'A');
        await tick();
        await make(ada, 'B');
        await tick();
        const c = await make(ada, 'C');
        await make(bob, 'of Bob');
        await tick();
        await share(await save(a, ada, 'A2'), ada, bob, eve);
        expect(await titles(ada)).to.deep.equal(['A2', 'C', 'B']);
        const page = await repo.list(ada, { skip: 1, limit: 1 });
        expect(page).to.deep.equal({ rows: [{ _id: c._id, ownerUserId: ada.userId, title: 'C', version: 1, readers: 0, savedAt: c.savedAt, createdAt: c.createdAt }], total: 3 });
        expect((await repo.list(ada, { skip: 0, limit: 1 })).rows[0]).to.include({ _id: a._id, version: 2, readers: 2 });
        expect((await repo.list({ orgId: fx().newId(), userId: ada.userId }, { skip: 0, limit: 10 })).total).to.equal(0);
        expect((await repo.list({ orgId, userId: 'nobody' }, { skip: 0, limit: 10 })).total).to.equal(0);
      });

      it('finds words of a title in any case and script, as they are written, among the own ones only', async () => {
        for (const title of ['Überfällig 100%', 'a.b (Q1) [x]', 'under_score \\ back', 'Отчёт']) await make(ada, title);
        await make(bob, 'Überfällig of Bob');
        const found = async (search: string): Promise<string[]> => {
          const { rows, total } = await repo.list(ada, { skip: 0, limit: 10, search });
          expect(total, search).to.equal(rows.length);
          return rows.map((r) => r.title);
        };
        expect(await found('ÜBERFÄLLIG')).to.deep.equal(['Überfällig 100%']);
        expect(await found('отч')).to.deep.equal(['Отчёт']);
        expect(await found('(q1) [')).to.deep.equal(['a.b (Q1) [x]']);
        expect(await found('E \\ B')).to.deep.equal(['under_score \\ back']);
        // none of these is a pattern
        for (const search of ['a_b', '.*', '%b', 'a.b.', 'grid']) expect(await found(search), search).to.deep.equal([]);
        expect(await found('')).to.have.length(4);
      });
    });

    describe('changes at the same time', () => {
      it('of two saves of version 3 one is kept and the other told', async () => {
        const three = await save(await save(await make(), ada, 'two'), ada, 'three');
        const answers = await Promise.all(['left', 'right'].map((t) => repo.saveVersion(ada, three._id, three, definition(t))));
        expect(answers.filter((a) => a === 'conflict')).to.have.length(1);
        const kept = dashboardOf(answers.find((a) => a !== 'conflict') ?? null);
        expect(kept.version).to.equal(4);
        expect(await open(ada, three._id)).to.deep.equal(kept);
        expect(await versions(ada, three._id)).to.deep.equal([4, 3, 2, 1]);
      });

      it('a save and a share that saw the same state do not both go through', async () => {
        const d = await make();
        const answers = await Promise.all([repo.saveVersion(ada, d._id, d, definition('new words')), repo.setShares(ada, d._id, d, { add: [user(bob)] })]);
        expect(answers.filter((a) => a === 'conflict')).to.have.length(1);
      });

      it('an old version or an old share revision is a conflict', async () => {
        const d = await make();
        const saved = await save(d, ada, 'two');
        expect(await repo.saveVersion(ada, d._id, d, definition('late'))).to.equal('conflict');
        expect(await repo.setShares(ada, d._id, d, { add: [user(bob)] })).to.equal('conflict');
        const shared = await share(saved, ada, bob);
        expect(await repo.saveVersion(ada, d._id, saved, definition('late'))).to.equal('conflict');
        expect(await open(ada, d._id)).to.deep.equal(shared);
      });
    });

    describe('how many one person can have', () => {
      it('at most 200, however quickly they are made; what a person is given counts, and is never refused', async () => {
        await make(bob, 'from Bob 1');
        await make(bob, 'from Bob 2');
        await repo.handOver(orgId, bob.userId, ada.userId, 'all');
        const first = await make(ada, 'First', 'k1');
        for (let n = 3; n < MAX_DASHBOARDS - 1; n += 1) await make(ada, `d${String(n)}`);
        const count = async (who: DashboardPerson): Promise<number> => (await repo.list(who, { skip: 0, limit: 1 })).total;
        expect(await count(ada)).to.equal(MAX_DASHBOARDS - 1);
        for (let n = 0; n < 12; n += 1) {
          const same = await Promise.all(Array.from({ length: 6 }, () => repo.create({ owner: ada, definition: definition('last'), repeatKey: `last${String(n)}` })));
          const ids = same.map((a) => dashboardOf(a)._id);
          expect(new Set(ids).size, `one request for the last place, sent six times: ${ids.join()}`).to.equal(1);
          expect(await repo.remove(ada, ids[0]!)).to.equal(true);
        }
        const answers = await Promise.all(Array.from({ length: 8 }, (_, n) => repo.create({ owner: ada, definition: definition(`late ${String(n)}`) })));
        expect(answers.filter((a) => a === 'too-many')).to.have.length(7);
        expect(await count(ada)).to.equal(MAX_DASHBOARDS);
        expect(await repo.create({ owner: ada, definition: definition('First'), repeatKey: 'k1' }), 'sent again, it is still answered').to.deep.equal({ ...first, repeated: true });
        expect(await repo.create({ owner: ada, definition: definition('x'), repeatKey: 'k2' })).to.equal('too-many');
        await repo.remove(ada, first._id);
        await make(ada, 'in its place');
        expect(await repo.create({ owner: ada, definition: definition('x') })).to.equal('too-many');
        await make(bob, 'from Bob 3');
        expect(await repo.handOver(orgId, bob.userId, ada.userId, 'all')).to.equal(1);
        expect(await count(ada)).to.equal(MAX_DASHBOARDS + 1);
        expect(await repo.giveBack(orgId, bob.userId)).to.equal(3);
        await make(ada, 'room again');
        expect(await count(bob), 'and nobody else is held up').to.equal(3);
        await make(bob, 'his own');
      }).timeout(120_000);
    });

    describe('a repeat key', () => {
      it('makes one dashboard, however often and however quickly it is sent', async () => {
        const answers = await Promise.all(Array.from({ length: 6 }, () => repo.create({ owner: ada, definition: definition('Once'), repeatKey: 'k1' })));
        expect(new Set(answers.map((a) => dashboardOf(a)._id)).size).to.equal(1);
        expect(answers.filter((a) => typeof a !== 'string' && !a.repeated), 'one of them made it, and the others say so').to.have.length(1);
        expect((await repo.list(ada, { skip: 0, limit: 10 })).total).to.equal(1);
      });

      it('gives the dashboard as it is now, and is refused for another definition', async () => {
        const saved = await share(await save(await make(ada, 'First', 'k1'), ada, 'Changed since'), ada, bob);
        expect(await repo.create({ owner: ada, definition: definition('First'), repeatKey: 'k1' })).to.deep.equal({ ...saved, repeated: true });
        expect(await repo.create({ owner: ada, definition: definition('Other'), repeatKey: 'k1' })).to.equal('key-reused');
        expect(await titles(ada)).to.deep.equal(['Changed since']);
      });

      it('names nothing for anybody else: the same key gives another person their own', async () => {
        const d = await make(ada, 'Private to Ada', 'k1');
        const ofBob = await make(bob, 'Private to Ada', 'k1');
        expect(ofBob._id).to.not.equal(d._id);
        expect(ofBob.ownerUserId).to.equal(bob.userId);
        expect(await repo.create({ owner: eve, definition: definition('Something else'), repeatKey: 'k1' })).to.be.an('object');
        const elsewhere = { orgId: fx().newId(), userId: ada.userId };
        expect(dashboardOf(await repo.create({ owner: elsewhere, definition: definition('x'), repeatKey: 'k1' })).orgId).to.equal(elsewhere.orgId);
      });

      it('ends with the dashboard, and does not stop a hand-over to somebody who used the same', async () => {
        const d = await make(ada, 'A', 'k1');
        await repo.remove(ada, d._id);
        expect((await make(ada, 'Another', 'k1'))._id).to.not.equal(d._id);
        await make(bob, 'B', 'k1');
        expect(await repo.handOver(orgId, ada.userId, bob.userId, 'all')).to.equal(1);
        expect(await titles(bob)).to.have.members(['Another', 'B']);
        // Bob's own still answers to his key
        expect(dashboardOf(await repo.create({ owner: bob, definition: definition('B'), repeatKey: 'k1' })).definition?.data.title).to.equal('B');
        await make(ada, 'Again', 'k1');
        expect(await repo.giveBack(orgId, ada.userId)).to.equal(1);
        expect(await titles(ada)).to.have.members(['Again', 'Another']);
      });
    });

    describe('earlier versions', () => {
      it('a number that is no version of it is none', async () => {
        const d = await make();
        for (const version of [0, -1, 1.5, 2 ** 40, NaN]) expect(await repo.findVersion(ada, d._id, version), String(version)).to.equal(null);
      });

      it('are listed for the owner, and one can be read to restore it', async () => {
        const d = await make(ada, 'one');
        const two = await save(d, ada, 'two');
        expect(await repo.history(ada, d._id)).to.deep.equal([
          { version: 2, title: 'two', savedBy: ada.userId, savedAt: two.savedAt },
          { version: 1, title: 'one', savedBy: ada.userId, savedAt: d.savedAt },
        ]);
        expect((await repo.findVersion(ada, d._id, 1))?.definition?.data).to.deep.equal(d.definition?.data);
        expect((await repo.findVersion(ada, d._id, 2))?.definition?.data.title).to.equal('two');
        expect(await repo.findVersion(ada, d._id, 3)).to.equal(null);
      });

      it(`keeps the newest ${String(KEPT_VERSIONS)} of the largest dashboards, saves them quickly, and never reads them to show one`, async function () {
        this.timeout(120_000);
        const large = largeDefinition('Large');
        expect(canonicalJsonBytes(large).length, 'close to the limit').to.be.within(MAX_BYTES * 0.9, MAX_BYTES - 200);
        let d = dashboardOf(await repo.create({ owner: ada, definition: large }));
        const times: number[] = [];
        for (let i = 0; i < KEPT_VERSIONS + 3; i += 1) {
          const start = performance.now();
          d = dashboardOf(await repo.saveVersion(ada, d._id, d, largeDefinition(`Version ${String(d.version + 1)}`)));
          times.push(performance.now() - start);
        }
        const kept = await versions(ada, d._id);
        expect(kept).to.deep.equal(Array.from({ length: KEPT_VERSIONS + 1 }, (_, i) => d.version - i));
        expect(await repo.findVersion(ada, d._id, d.version - KEPT_VERSIONS)).to.not.equal(null);
        expect(await repo.findVersion(ada, d._id, d.version - KEPT_VERSIONS - 1)).to.equal(null);
        expect(JSON.stringify(await fx().stored(orgId)).length, 'the history is as large as it gets').to.be.greaterThan(KEPT_VERSIONS * MAX_BYTES * 0.9);

        const median = times.slice(-9).sort((a, b) => a - b)[4];
        expect(median, 'a save beside 3 MB of history, ms').to.be.lessThan(1000);
        const shown: Array<[string, () => Promise<unknown>, number]> = [
          ['list', () => repo.list(ada, { skip: 0, limit: 100 }), 20_000],
          ['open', () => open(ada, d._id), 3 * MAX_BYTES],
          ['history', () => repo.history(ada, d._id), 40_000],
          ['save', async () => (d = dashboardOf(await repo.saveVersion(ada, d._id, d, largeDefinition('Again')))), 3 * MAX_BYTES],
          ['share', async () => (d = await share(d, ada, bob)), 3 * MAX_BYTES],
        ];
        for (const [name, run, limit] of shown) expect(await fx().bytesRead(run), `bytes the store answers to ${name}`).to.be.within(1, limit);
      });
    });

    describe('who it is shared with', () => {
      it('adds and removes people, keeps who added each, and counts up the share revision', async () => {
        let d = await share(await make(), ada, bob);
        expect(d).to.include({ version: 1, shareRevision: 1 });
        expect(d.shares[0]).to.deep.include({ principal: user(bob), sharedBy: ada.userId });
        const since = d.shares[0]?.sharedAt;
        await tick();
        d = await share(d, ada, eve, bob);
        expect(readersOf(d)).to.deep.equal([bob.userId, eve.userId]);
        expect(d.shares[0]?.sharedAt).to.deep.equal(since);
        d = dashboardOf(await repo.setShares(ada, d._id, d, { remove: [user(bob)] }));
        expect(readersOf(d)).to.deep.equal([eve.userId]);
        expect(d.shareRevision).to.equal(3);
        expect(await open(ada, d._id)).to.deep.equal(d);
      });

      it('never lists the owner or somebody whose id is no id', async () => {
        const d = dashboardOf(await repo.setShares(ada, (await make())._id, { version: 1, shareRevision: 0 }, { add: [user(ada), { type: 'user', id: '$owner' }] }));
        expect(d.shares).to.deep.equal([]);
      });

      it(`has at most ${String(MAX_SHARES)} people`, async () => {
        const d = await share(await make(), ada, ...Array.from({ length: MAX_SHARES }, someone));
        expect(d.shares).to.have.length(MAX_SHARES);
        expect(await repo.setShares(ada, d._id, d, { add: [user(bob)] })).to.equal('too-many');
        expect(await open(ada, d._id)).to.deep.equal(d);
        const swapped = dashboardOf(await repo.setShares(ada, d._id, d, { add: [user(bob)], remove: [{ type: 'user', id: readersOf(d)[0] ?? '' }] }));
        expect(swapped.shares).to.have.length(MAX_SHARES);
      });

      it('an owner who read it before is not counted among its readers, and anybody can be taken off a list that is too long', async () => {
        const heir = someone();
        const d = await share(await make(), ada, heir, ...Array.from({ length: MAX_SHARES - 1 }, someone));
        await repo.handOver(orgId, ada.userId, heir.userId, 'all');
        const full = dashboardOf(await repo.setShares(heir, d._id, d, { add: [user(bob)] }));
        expect(readersOf(full).filter((r) => r !== heir.userId)).to.have.length(MAX_SHARES);
        expect(await repo.setShares(heir, d._id, full, { add: [user(eve)] })).to.equal('too-many');
        // Somebody else takes it over: now the earlier heir reads it as well, one more than a share may add.
        const next = someone();
        await repo.handOver(orgId, heir.userId, next.userId, 'all');
        const less = dashboardOf(await repo.setShares(next, d._id, full, { remove: [user(bob)] }));
        expect(readersOf(less)).to.not.include(bob.userId);
      });

      it('an administrator takes every reader off by organisation and id, and changes nothing else', async () => {
        const d = await share(await save(await make(), ada, 'two'), ada, bob, eve);
        expect(await repo.unshareAll(fx().newId(), d._id, eve.userId), 'another organisation').to.equal(null);
        expect(await repo.unshareAll(orgId, fx().newId(), eve.userId)).to.equal(null);
        expect(await repo.unshareAll(orgId, 'nope', eve.userId)).to.equal(null);
        expect(await open(ada, d._id)).to.deep.equal(d);
        expect(await repo.unshareAll(orgId, d._id, eve.userId)).to.deep.equal({ ownerUserId: ada.userId, readers: 2 });
        const stopped = dashboardOf(await open(ada, d._id));
        expect(stopped.sharingStopped?.by).to.equal(eve.userId);
        expect(stopped).to.deep.equal({ ...d, shares: [], shareRevision: d.shareRevision + 1, sharingStopped: stopped.sharingStopped });
        expect(await versions(ada, d._id)).to.deep.equal([2, 1]);
        expect(await repo.setShares(ada, d._id, d, { add: [user(bob)] }), 'a share that was under way').to.equal('conflict');
        expect(await repo.unshareAll(orgId, d._id, eve.userId), 'nobody reads it').to.equal(null);
        expect(await open(ada, d._id)).to.include({ shareRevision: d.shareRevision + 1 });
      });
    });

    describe('hand-over and give-back', () => {
      it('gives the heir the current version only, with its readers', async () => {
        const d = await share(await save(await make(ada, 'before sharing'), ada, 'now'), ada, bob);
        await make(bob, 'of Bob');
        expect(await repo.handOver(orgId, ada.userId, eve.userId, 'all')).to.equal(1);
        expect(await open(ada, d._id)).to.equal(null);
        const heirs = await open(eve, d._id);
        expect(heirs?.ownedSince).to.be.instanceOf(Date);
        expect(heirs).to.deep.equal({ ...d, ownerUserId: eve.userId, ownedSince: heirs?.ownedSince });
        expect(await repo.history(eve, d._id)).to.deep.equal([{ version: 2, title: 'now', savedBy: ada.userId, savedAt: d.savedAt }]);
        expect(await repo.findVersion(eve, d._id, 1)).to.equal(null);
        expect(placesOf(await fx().stored(orgId), 'before sharing')).to.deep.equal([]);
        expect(await titles(bob)).to.deep.equal(['of Bob']);
      });

      it('goes on only where one of the people named reads it: whoever is not named does not count', async () => {
        await share(await make(ada, 'read by Bob'), ada, bob);
        await share(await make(ada, 'read by somebody who has left'), ada, eve);
        const heir = someone();
        expect((await repo.readersOf(orgId, ada.userId)).sort()).to.deep.equal([bob.userId, eve.userId].sort());
        expect(await repo.handOver(orgId, ada.userId, heir.userId, readBy())).to.equal(0);
        expect(await repo.handOver(orgId, ada.userId, heir.userId, readBy(ada, bob))).to.equal(1);
        expect([await titles(ada), await titles(heir)]).to.deep.equal([['read by somebody who has left'], ['read by Bob']]);
      });

      it('can hand over only what somebody else reads', async () => {
        await make(ada, 'private');
        await share(await make(ada, 'shared'), ada, bob);
        expect(await repo.readersOf(orgId, ada.userId)).to.deep.equal([bob.userId]);
        expect(await repo.handOver(orgId, ada.userId, eve.userId, readBy(bob))).to.equal(1);
        expect(await titles(ada)).to.deep.equal(['private']);
        expect(await titles(eve)).to.deep.equal(['shared']);
      });

      it('an heir who was the only reader has a private one', async () => {
        const d = await share(await make(), ada, bob);
        await repo.handOver(orgId, ada.userId, bob.userId, readBy(bob));
        expect((await repo.list(bob, { skip: 0, limit: 1 })).rows[0]).to.include({ _id: d._id, readers: 0 });
        expect(await repo.readersOf(orgId, bob.userId), 'nobody but himself').to.deep.equal([]);
        expect(await repo.handOver(orgId, bob.userId, eve.userId, readBy(bob))).to.equal(0);
        // and reads it again once it goes back
        await repo.giveBack(orgId, ada.userId);
        expect(readersOf(await open(ada, d._id))).to.deep.equal([bob.userId]);
      });

      it('can run again, and writes nothing when there is nothing to move', async () => {
        await make(bob, 'of Bob');
        const before = await fx().stored(orgId);
        for (const which of ['all', readBy(bob)] as const) expect(await repo.handOver(orgId, ada.userId, eve.userId, which)).to.equal(0);
        expect(await repo.giveBack(orgId, ada.userId)).to.equal(0);
        expect(await repo.erasePerson(orgId, ada.userId)).to.equal(0);
        expect(await repo.handOver(orgId, bob.userId, bob.userId, 'all'), 'to themselves').to.equal(0);
        expect(await repo.handOver(fx().newId(), bob.userId, eve.userId, 'all'), 'in another organisation').to.equal(0);
        expect(await fx().stored(orgId)).to.deep.equal(before);
        const d = await make(ada, 'of Ada');
        expect(await repo.handOver(orgId, ada.userId, eve.userId, 'all')).to.equal(1);
        const moved = await fx().stored(orgId);
        expect(await repo.handOver(orgId, ada.userId, eve.userId, 'all')).to.equal(0);
        expect(await fx().stored(orgId)).to.deep.equal(moved);
        expect(await repo.giveBack(orgId, ada.userId)).to.equal(1);
        expect(await repo.giveBack(orgId, ada.userId)).to.equal(0);
        expect(await open(ada, d._id)).to.deep.equal(d);
      });

      it('gives it back as it is by then, with the edits of the heir and without earlier versions', async () => {
        const d = await share(await make(ada, 'of Ada'), ada, bob);
        await repo.handOver(orgId, ada.userId, eve.userId, 'all');
        const edited = await save(d, eve, 'edited by Eve');
        expect(await repo.giveBack(orgId, ada.userId)).to.equal(1);
        expect(await open(ada, d._id)).to.deep.equal({ ...edited, ownerUserId: ada.userId, ownedSince: null });
        expect(await repo.history(ada, d._id)).to.deep.equal([{ version: 2, title: 'edited by Eve', savedBy: eve.userId, savedAt: edited.savedAt }]);
        expect(await titles(eve)).to.deep.equal([]);
      });

      it('gives it back from whoever has it: to the second owner, or to the first', async () => {
        await make(ada, 'one');
        await make(ada, 'two');
        await repo.handOver(orgId, ada.userId, bob.userId, 'all');
        await repo.handOver(orgId, bob.userId, eve.userId, 'all');
        expect(await titles(eve)).to.have.members(['one', 'two']);
        // the second owner, and then still the first
        expect(await repo.giveBack(orgId, bob.userId)).to.equal(2);
        expect(await titles(bob)).to.have.members(['one', 'two']);
        await repo.handOver(orgId, bob.userId, eve.userId, 'all');
        expect(await repo.giveBack(orgId, ada.userId)).to.equal(2);
        expect(await titles(ada)).to.have.members(['one', 'two']);
        // which forgot the later ones
        expect(await repo.giveBack(orgId, bob.userId)).to.equal(0);
        expect(await titles(ada)).to.have.members(['one', 'two']);
      });

      it('a second give-back moves nothing and keeps what the person has made since, also where others had it before them', async () => {
        const d = await make(ada, 'of Ada');
        await repo.handOver(orgId, ada.userId, bob.userId, 'all');
        await repo.handOver(orgId, bob.userId, eve.userId, 'all');
        expect(await repo.giveBack(orgId, bob.userId)).to.equal(1);
        const edited = await save(dashboardOf(await open(bob, d._id)), bob, 'by Bob since');
        const before = await fx().stored(orgId);
        expect(await repo.giveBack(orgId, bob.userId)).to.equal(0);
        expect(await fx().stored(orgId)).to.deep.equal(before);
        expect(await versions(bob, d._id)).to.deep.equal([edited.version, edited.version - 1]);
        expect(await repo.giveBack(orgId, ada.userId), 'and Ada can still have it back').to.equal(1);
      });

      it('two owners restored at once: the first has it, whatever the order', async () => {
        for (let i = 0; i < 12; i += 1) {
          const [a, b, c] = [someone(), someone(), someone()];
          const d = await make(a);
          await repo.handOver(orgId, a.userId, b.userId, 'all');
          await repo.handOver(orgId, b.userId, c.userId, 'all');
          await Promise.all([repo.giveBack(orgId, a.userId), repo.giveBack(orgId, b.userId)]);
          expect(await open(a, d._id), 'the first owner').to.not.equal(null);
          expect(await repo.giveBack(orgId, b.userId)).to.equal(0);
        }
      });

      it('a restore beside another hand-over ends with the person restored', async () => {
        for (let i = 0; i < 12; i += 1) {
          const [a, b, c] = [someone(), someone(), someone()];
          const d = await make(a);
          await repo.handOver(orgId, a.userId, b.userId, 'all');
          await Promise.all([repo.giveBack(orgId, a.userId), repo.handOver(orgId, b.userId, c.userId, 'all')]);
          expect(await open(a, d._id)).to.not.equal(null);
          expect(await repo.giveBack(orgId, b.userId)).to.equal(0);
        }
      });

      it('the last reader taken off beside a hand-over of shared ones: a private one never moves', async () => {
        for (let i = 0; i < 12; i += 1) {
          const [a, b, c] = [someone(), someone(), someone()];
          const d = await share(await make(a), a, b);
          const [unshared, moved] = await Promise.all([
            repo.setShares(a, d._id, d, { remove: [user(b)] }),
            repo.handOver(orgId, a.userId, c.userId, readBy(b)),
          ]);
          expect(moved === 1, 'moved only while it was shared').to.equal(unshared === null);
        }
      });

      it(`remembers ${String(KEPT_HAND_OVERS)} hand-overs; past that the oldest person cannot get it back`, async () => {
        const people = Array.from({ length: KEPT_HAND_OVERS + 2 }, someone);
        const d = await make(people[0]);
        for (let i = 0; i + 1 < people.length; i += 1) await repo.handOver(orgId, people[i]!.userId, people[i + 1]!.userId, 'all');
        expect(await repo.giveBack(orgId, people[0]!.userId)).to.equal(0);
        expect(await repo.giveBack(orgId, people[1]!.userId)).to.equal(1);
        expect(await open(people[1]!, d._id)).to.not.equal(null);
      });

      it('an erase of whoever had it before keeps since when its owner has it, also after it goes back', async () => {
        const [a, b, c] = [someone(), someone(), someone()];
        const d = await share(await make(a), a, bob);
        await repo.handOver(orgId, a.userId, b.userId, 'all');
        const sinceB = (await open(b, d._id))?.ownedSince;
        await repo.handOver(orgId, b.userId, c.userId, 'all');
        const sinceC = (await open(c, d._id))?.ownedSince;
        expect([sinceB, sinceC].every((at) => at instanceof Date)).to.equal(true);
        expect(await repo.erasePerson(orgId, a.userId)).to.equal(1);
        expect((await open(c, d._id))?.ownedSince).to.deep.equal(sinceC);
        expect(await repo.giveBack(orgId, a.userId), 'nobody gets it back by the place without a name').to.equal(0);
        expect(await repo.giveBack(orgId, b.userId)).to.equal(1);
        expect((await open(b, d._id))?.ownedSince, 'the one before is erased').to.deep.equal(sinceB);
        await repo.handOver(orgId, b.userId, c.userId, 'all');
        const again = (await open(c, d._id))?.ownedSince;
        await repo.erasePerson(orgId, b.userId);
        expect((await open(c, d._id))?.ownedSince).to.deep.equal(again);
      });
    });

    describe('two things at once', () => {
      const ROUNDS = 8;
      const text = async (): Promise<string> => JSON.stringify(await fx().stored(orgId));

      it('an erase beside a hand-over from that person leaves the id nowhere', async () => {
        for (let i = 0; i < ROUNDS; i += 1) {
          const [a, h] = [someone(), someone()];
          for (let n = 0; n < 4; n += 1) await share(await make(a, `d${String(n)}`), a, h);
          await Promise.all([repo.handOver(orgId, a.userId, h.userId, 'all'), repo.erasePerson(orgId, a.userId)]);
          expect(await text()).to.not.contain(a.userId);
        }
      });

      it('an erase beside whatever the owner does with what that person had saved leaves the id nowhere', async () => {
        const act = {
          save: (h: DashboardPerson, d: DashboardDto) => repo.saveVersion(h, d._id, d, definition('by the owner'), true),
          share: (h: DashboardPerson, d: DashboardDto) => repo.setShares(h, d._id, d, { add: [{ type: 'user', id: someone().userId }], remove: [{ type: 'user', id: bob.userId }] }),
          'hand over': (h: DashboardPerson) => repo.handOver(orgId, h.userId, eve.userId, 'all'),
          'take readers off': (_h: DashboardPerson, d: DashboardDto) => repo.unshareAll(orgId, d._id, eve.userId),
          delete: (h: DashboardPerson, d: DashboardDto) => repo.remove(h, d._id),
        };
        for (let i = 0; i < 20; i += 1)
          for (const [name, change] of Object.entries(act)) {
            const [a, h] = [someone(), someone()];
            const [one, two] = [await make(h), await make(h)];
            await repo.handOver(orgId, h.userId, a.userId, 'all');
            // Once given back, nothing remembers that `a` had them: one names them as who saved it and who shared it, the other by the save alone.
            const made = [await save(await share(one, a, bob), a, 'by the heir'), await save(two, a, 'by the heir')];
            await repo.giveBack(orgId, h.userId);
            await Promise.all([repo.erasePerson(orgId, a.userId), ...made.map((d) => change(h, d))]);
            expect(placesOf(await fx().stored(orgId), a.userId), name).to.deep.equal([]);
            await Promise.all([repo.erasePerson(orgId, h.userId), repo.erasePerson(orgId, eve.userId)]);
          }
      }).timeout(120_000);

      it('a save beside a hand-over is kept whole or refused', async () => {
        for (let i = 0; i < ROUNDS; i += 1) {
          const [a, h] = [someone(), someone()];
          const d = await make(a, 'before');
          const [saved, moved] = await Promise.all([repo.saveVersion(a, d._id, d, definition('after')), repo.handOver(orgId, a.userId, h.userId, 'all')]);
          expect(moved).to.equal(1);
          expect((await open(h, d._id))?.definition?.data.title).to.equal(saved === null ? 'before' : 'after');
          expect(await versions(h, d._id)).to.have.length(1);
          expect(await open(a, d._id)).to.equal(null);
        }
      });

      it('a save, a change of readers or a removal by the heir beside a give-back has one outcome', async () => {
        for (let i = 0; i < ROUNDS * 3; i += 1) {
          const [a, h, reader] = [someone(), someone(), someone()];
          const d = await make(a, 'of Ada');
          await repo.handOver(orgId, a.userId, h.userId, 'all');
          const seen = dashboardOf(await open(h, d._id));
          const act = (['save', 'share', 'remove'] as const)[i % 3];
          const [did, back] = await Promise.all([
            act === 'save'
              ? repo.saveVersion(h, d._id, seen, definition('by the heir'), true)
              : act === 'share'
                ? repo.setShares(h, d._id, seen, { add: [user(reader)] })
                : repo.remove(h, d._id),
            repo.giveBack(orgId, a.userId),
          ]);
          if (did === true) {
            expect(back).to.equal(0);
            expect(await text()).to.not.contain(d._id);
            continue;
          }
          expect(back).to.equal(1);
          const now = dashboardOf(await open(a, d._id));
          expect(now.version).to.equal(act === 'save' && did ? 2 : 1);
          expect(now.shares).to.have.length(act === 'share' && did ? 1 : 0);
          expect(await versions(a, d._id)).to.have.length(1);
        }
      });

      it('three give-backs at once move it once', async () => {
        for (let i = 0; i < ROUNDS; i += 1) {
          const [a, h] = [someone(), someone()];
          const d = await make(a);
          await repo.handOver(orgId, a.userId, h.userId, 'all');
          const moved = await Promise.all([1, 2, 3].map(() => repo.giveBack(orgId, a.userId)));
          expect(moved.reduce((x, y) => x + y, 0)).to.equal(1);
          expect([await open(h, d._id), (await open(a, d._id))?._id]).to.deep.equal([null, d._id]);
        }
      });
    });

    describe('erasing a person', () => {
      /** Dashboards of Bob that name Ada in every way one can, one that does not, and her own. */
      const world = async (): Promise<{ named: string[]; untouched: DashboardDto }> => {
        // she only had it for a while: written by Bob, handed over by her
        const passed = await make(bob, 'passed through');
        await repo.handOver(orgId, bob.userId, ada.userId, 'all');
        await repo.handOver(orgId, ada.userId, bob.userId, 'all');
        // she wrote its current version and shared it
        const heirloom = await share(await make(ada, 'heirloom'), ada, eve);
        await repo.handOver(orgId, ada.userId, bob.userId, 'all');
        // the same, saved by Bob since, so that she wrote an earlier version
        const saved = await share(await make(ada, 'saved since'), ada, eve);
        await repo.handOver(orgId, ada.userId, bob.userId, 'all');
        await save(saved, bob, 'by Bob');
        const reads = await share(await make(bob, 'she reads it'), bob, ada, eve);
        const untouched = await share(await make(bob, 'of Bob and Eve'), bob, eve);
        await save(await make(ada, 'her own', 'k1'), ada, 'her own still');
        // she was an administrator, and stopped a share of Bob's
        const stopped = await share(await make(bob, 'no longer shared'), bob, eve);
        await repo.unshareAll(orgId, stopped._id, ada.userId);
        return { named: [heirloom._id, saved._id, reads._id, passed._id, stopped._id], untouched };
      };

      it("the table of columns is the store's own", async () => {
        expect((await fx().columns()).sort()).to.deep.equal(Object.keys(COLUMNS).sort());
      });

      it('leaves the id nowhere, deletes what they own and keeps what others own', async () => {
        const { named, untouched } = await world();
        const before = await Promise.all(named.map((id) => open(bob, id)));
        const people = Object.keys(COLUMNS).filter((c) => COLUMNS[c] === 'person');
        expect(placesOf(await fx().stored(orgId), ada.userId), 'every place that can hold a person holds her').to.deep.equal(people.sort());
        expect(await repo.erasePerson(orgId, ada.userId)).to.equal(named.length + 1);
        expect(placesOf(await fx().stored(orgId), ada.userId)).to.deep.equal([]);
        expect((await repo.list(ada, { skip: 0, limit: 10 })).total).to.equal(0);
        for (const [i, id] of named.entries()) {
          const now = await open(bob, id);
          expect(now?.definition, id).to.deep.equal(before[i]?.definition);
          expect(readersOf(now)).to.deep.equal(readersOf(before[i]).filter((r) => r !== ada.userId));
          expect(now?.shareRevision, 'the share revision').to.be.greaterThan(before[i]?.shareRevision ?? Infinity);
        }
        expect(await open(bob, untouched._id)).to.deep.equal(untouched);
        const erased = await fx().stored(orgId);
        expect(await repo.erasePerson(orgId, ada.userId), 'again').to.equal(0);
        expect(await fx().stored(orgId)).to.deep.equal(erased);
      });

      it('refuses a change of readers that saw the dashboard before, or it would write the person back', async () => {
        const seen = await share(await make(bob), bob, ada);
        await repo.erasePerson(orgId, ada.userId);
        expect(await repo.setShares(bob, seen._id, seen, { add: [user(eve)] })).to.equal('conflict');
        expect(await repo.saveVersion(bob, seen._id, seen, definition('late'))).to.equal('conflict');
      });

      it('leaves neither of two earlier owners, whichever goes first', async () => {
        for (const order of [[0, 1], [1, 0]]) {
          const [a, h, last] = [someone(), someone(), someone()];
          const d = await share(await make(a, 'heirloom'), a, h, last);
          await repo.handOver(orgId, a.userId, h.userId, 'all');
          await save(dashboardOf(await open(h, d._id)), h, 'by the heir');
          await repo.handOver(orgId, h.userId, last.userId, 'all');
          for (const i of order) await repo.erasePerson(orgId, [a, h][i]!.userId);
          const left = JSON.stringify(await fx().stored(orgId));
          expect(left).to.not.contain(a.userId).and.not.contain(h.userId);
          expect((await open(last, d._id))?.definition?.data.title).to.equal('by the heir');
          expect(await repo.giveBack(orgId, a.userId)).to.equal(0);
        }
      });

      it('keeps to the organisation', async () => {
        const elsewhere = { orgId: fx().newId(), userId: ada.userId };
        const d = dashboardOf(await repo.create({ owner: elsewhere, definition: definition('elsewhere') }));
        await make();
        expect(await repo.erasePerson(orgId, ada.userId)).to.equal(1);
        expect(await open(elsewhere, d._id)).to.deep.equal(d);
      });

      it('nor does a hand-over or a give-back leave the organisation, though the people have the same ids there', async () => {
        const elsewhere = { orgId: fx().newId(), userId: ada.userId };
        const d = dashboardOf(await repo.create({ owner: elsewhere, definition: definition('elsewhere') }));
        await share(d, elsewhere, eve);
        await make(ada, 'read by nobody here');
        expect(await repo.readersOf(orgId, ada.userId), 'who reads those of the same id there').to.deep.equal([]);
        expect(await repo.readersOf(elsewhere.orgId, ada.userId)).to.deep.equal([eve.userId]);
        await repo.erasePerson(orgId, ada.userId);
        expect(await repo.handOver(orgId, ada.userId, bob.userId, 'all')).to.equal(0);
        expect(await repo.handOver(elsewhere.orgId, ada.userId, bob.userId, 'all')).to.equal(1);
        const before = await fx().stored(elsewhere.orgId);
        expect(await repo.giveBack(orgId, ada.userId)).to.equal(0);
        expect(await repo.readersOf(orgId, bob.userId)).to.deep.equal([]);
        expect(await fx().stored(elsewhere.orgId)).to.deep.equal(before);
        expect(await repo.giveBack(elsewhere.orgId, ada.userId)).to.equal(1);
        expect((await open(elsewhere, d._id))?._id).to.equal(d._id);
      });

      it('lets the others who had a dashboard have it back', async () => {
        const d = await make(ada);
        await repo.handOver(orgId, ada.userId, bob.userId, 'all');
        await repo.handOver(orgId, bob.userId, eve.userId, 'all');
        await repo.erasePerson(orgId, ada.userId);
        expect(await repo.giveBack(orgId, ada.userId)).to.equal(0);
        expect(await repo.giveBack(orgId, bob.userId)).to.equal(1);
        expect(await open(bob, d._id)).to.not.equal(null);
      });

      it('stopped half-way, is finished by the next run', async () => {
        await world();
        await fx().dieAfterFirstWrite(() => repo.erasePerson(orgId, ada.userId));
        expect(placesOf(await fx().stored(orgId), ada.userId), 'stopped before the end').to.not.deep.equal([]);
        await repo.erasePerson(orgId, ada.userId);
        expect(placesOf(await fx().stored(orgId), ada.userId)).to.deep.equal([]);
      });
    });

    describe('more than one step can take', () => {
      const MANY = 2 * STEP_SIZE + 5;
      const makeMany = async (owner: DashboardPerson, ...readers: DashboardPerson[]): Promise<void> => {
        for (let n = 0; n < MANY; n += 1) {
          const d = await make(owner, `d${String(n)}`);
          if (readers.length > 0) await share(d, owner, ...readers);
        }
      };
      const count = async (who: DashboardPerson): Promise<number> => (await repo.list(who, { skip: 0, limit: 1 })).total;

      it('a hand-over and a give-back move so many at a time, 0 only when none is left, and can stop after any', async () => {
        await makeMany(ada, bob);
        await make(ada, 'private');
        const steps = async (step: () => Promise<number>): Promise<number[]> => [await step(), await step(), await step(), await step()];
        const moved = await steps(() => repo.handOver(orgId, ada.userId, eve.userId, readBy(bob)));
        expect(moved).to.deep.equal([STEP_SIZE, STEP_SIZE, 5, 0]);
        expect([await titles(ada), await count(eve)]).to.deep.equal([['private'], MANY]);
        expect(await repo.giveBack(orgId, ada.userId)).to.equal(STEP_SIZE);
        expect([await count(ada), await count(eve)], 'stopped after one').to.deep.equal([STEP_SIZE + 1, MANY - STEP_SIZE]);
        expect(await steps(() => repo.giveBack(orgId, ada.userId))).to.deep.equal([STEP_SIZE, 5, 0, 0]);
        expect([await count(ada), await count(eve)]).to.deep.equal([MANY + 1, 0]);
      });

      it('an erase starts no step once it is told to stop, and the next takes the rest', async () => {
        await makeMany(ada);
        await makeMany(bob, ada);
        /** Aborts when it has let `steps` begin. */
        const stopAfter = (steps: number): AbortSignal => {
          let begun = 0;
          return { throwIfAborted: () => { if ((begun += 1) > steps) throw new Error('told to stop'); } } as AbortSignal;
        };
        const erase = (steps: number): Promise<unknown> => repo.erasePerson(orgId, ada.userId, stopAfter(steps)).catch((e: Error) => e.message);
        const named = async (): Promise<number> => (await fx().stored(orgId)).filter((d) => placesOf([d], ada.userId).length > 0).length;
        const before = await named();
        expect(before).to.equal(2 * MANY);
        expect([await erase(0), await named()], 'none begun').to.deep.equal(['told to stop', before]);
        expect(await erase(2)).to.equal('told to stop');
        expect(await named()).to.be.within(before - 2 * STEP_SIZE, before - STEP_SIZE);
        const left = await named();
        // past those they owned, among those that name them
        expect(await erase(3)).to.equal('told to stop');
        expect(await named()).to.be.within(1, left - 1);
        await repo.erasePerson(orgId, ada.userId);
        expect([await named(), await count(bob)]).to.deep.equal([0, MANY]);
      });

      it('an erase takes them all, and one that was cut leaves the rest to the next', async () => {
        await makeMany(ada);
        await makeMany(bob, ada);
        const before = placesOf(await fx().stored(orgId), ada.userId);
        expect(before).to.not.deep.equal([]);
        await fx().dieAfterFirstWrite(() => repo.erasePerson(orgId, ada.userId));
        expect(await count(ada), 'at most one step was taken').to.be.within(MANY - STEP_SIZE, MANY);
        const left = await count(ada);
        expect(await repo.erasePerson(orgId, ada.userId)).to.equal(left + MANY);
        expect(placesOf(await fx().stored(orgId), ada.userId)).to.deep.equal([]);
        expect(await count(bob)).to.equal(MANY);
      });
    });

    describe('a connection lost in the middle', () => {
      it('leaves a save, a hand-over and a give-back done or not done, never half', async () => {
        let d = await save(await make(ada, 'one'), ada, 'two');
        await fx().dieAfterFirstWrite(() => repo.saveVersion(ada, d._id, d, definition('three')));
        d = dashboardOf(await open(ada, d._id));
        expect((await repo.history(ada, d._id)).map((v) => v.title)).to.deep.equal(d.version === 2 ? ['two', 'one'] : ['three', 'two', 'one']);

        await fx().dieAfterFirstWrite(() => repo.handOver(orgId, ada.userId, bob.userId, 'all'));
        const holder = (await open(ada, d._id)) ? ada : bob;
        expect(await versions(holder, d._id)).to.have.length(holder === ada ? d.version : 1);
        await repo.handOver(orgId, ada.userId, bob.userId, 'all');
        expect(await versions(bob, d._id)).to.deep.equal([d.version]);

        await fx().dieAfterFirstWrite(() => repo.giveBack(orgId, ada.userId));
        await repo.giveBack(orgId, ada.userId);
        expect(await open(ada, d._id)).to.not.equal(null);
        expect(await repo.giveBack(orgId, bob.userId)).to.equal(0);
      });
    });
  });
}
