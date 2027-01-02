// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

/**
 * The routes of a shared dashboard with the real sign-in and a real store, behind a query service that shows each person what a
 * drawn world lets them see: nobody is told a key, a name, another reader or a word that is not theirs. DASHBOARD_SHARING_ROUNDS
 * asks for more; a failure names its seed, which DASHBOARD_SHARING_SEED replays.
 */
import { randomBytes, randomInt } from 'node:crypto';
import { inspect } from 'node:util';
import { expect } from 'chai';
import jwt from 'jsonwebtoken';
import sinon from 'sinon';
import { setDashboardRepository } from '../../../../src/libs/repositories/dashboard';
import { AuthMiddleware } from '../../../../src/libs/middlewares/auth.middleware';
import { AuthTokenService } from '../../../../src/libs/services/authtoken.service';
import { Logger } from '../../../../src/libs/services/logger.service';
import { DashboardsFeature } from '../../../../src/modules/dashboards/feature';
import { captureLogRecords, newRequestId, recordsOf } from '../../../helpers/log-capture';
import { DashboardsHttp, refusalOf, type Answer, type Asked, type Json } from '../../../modules/dashboards/support/dashboards-http';
import { bearer, SECRET, session, type Person, type RoutesWorld } from '../../../stores/contract/dashboard-routes.contract';

const ROUNDS = Number(process.env.DASHBOARD_SHARING_ROUNDS ?? 3);
const SEED = Number(process.env.DASHBOARD_SHARING_SEED ?? randomInt(1 << 30));
const NOBODY = 'f'.repeat(24);

interface Named extends Person {
  name: string;
}
interface Key {
  kind: string;
  id: string;
  name: string;
}
type Where = Record<string, unknown>;

/** mulberry32: whole numbers below `n`, the same for the same seed. */
const generator = (seed: number) => (n: number): number => {
  seed = (seed + 0x6d2b79f5) | 0;
  let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
  t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
  return ((t ^ (t >>> 14)) >>> 0) % n;
};
/** A word that stands nowhere else. */
const word = (of: string): string => `zq${of}${randomBytes(4).toString('hex')}`;

const TICKETS = { field: 'record_type', in: ['TICKET'] };
const tileOf = (title: string, query: string): Json => ({ type: 'number', title, width: 'third', query });
const definitionOf = (title: string, queries: Json, tiles: Json[]): Json => ({
  schemaVersion: 1, title, layout: 'grid', timezone: 'viewer', weekStartsOn: 'monday', refreshSeconds: 300, queries, tiles,
});
/** One tile that counts what meets `where`. */
const oneTile = (where: Where, title = 'Agreed'): Json => definitionOf(title, { q: { where: [where] } }, [tileOf('Open', 'q')]);
const INSIDE = { container: { ids: ['c-1'] } };

const KINDS = ['container', 'parent', 'person'];
/** Every key a definition names, wherever it stands. */
export const keysOf = (value: unknown): { kind: string; id: string }[] => {
  if (Array.isArray(value)) return value.flatMap(keysOf);
  if (value === null || typeof value !== 'object') return [];
  return Object.entries(value as Json).flatMap(([kind, inner]) =>
    KINDS.includes(kind) && Array.isArray((inner as Json)?.ids) ? ((inner as Json).ids as string[]).map((id) => ({ kind, id })) : keysOf(inner),
  );
};
/** What the queries ask as somebody keeps it who may see `may`: without the other keys, and with the mark where one was. */
const keptBy = (queries: Json, may: Map<string, string>): Json[] =>
  Object.values(JSON.parse(JSON.stringify(queries), (kind, value: Json) => {
    if (!KINDS.includes(kind) || !Array.isArray(value.ids)) return value;
    const { ids, ...rest } = value as { ids: string[] };
    const kept = ids.filter((id) => may.has(id));
    return kept.length === ids.length ? value : { ...rest, ...(kept.length > 0 ? { ids: kept } : {}), removed: true };
  }) as Json);

export function describeSharingRoutes(world: RoutesWorld): void {
  describe(`a shared dashboard and what each person is told, on a real ${world.store}`, function () {
    this.timeout(240_000);
    const api = new DashboardsHttp();
    /** For each person the keys they may see, with the name. Any other is one that is hidden or missing. */
    let sight = new Map<string, Map<string, string>>();

    const asker = (asked: Asked): string => (jwt.decode((asked.headers.authorization ?? '').replace('Bearer ', '')) as { userId: string }).userId;
    /** As the query service answers: words and names for this person alone. */
    const answer = (asked: Asked): { body: unknown } => {
      const may = sight.get(asker(asked)) ?? new Map<string, string>();
      const { queries, tiles } = asked.body.definition as { queries: Json; tiles: Json[] };
      const told = tiles.map((t, n) => ({
        tile: (t.id as string | undefined) ?? n,
        type: t.type as string,
        status: 'ok',
        sentence: keysOf(queries[t.query as string]).map(({ kind, id }) => (may.has(id) ? { text: may.get(id), kind } : { text: "something you can't open", kind: 'text' })),
      }));
      return asked.path.endsWith('describe')
        ? { body: { tiles: told, requests: told.map((t) => ({ tiles: [t.tile], keyed: true })), names: keysOf(queries).map((k) => ({ ...k, name: may.get(k.id) ?? null })) } }
        : { body: { tiles: told.map((t) => ({ ...t, value: 7, reason: null })), timezone: 'UTC', timezoneOf: 'viewer', narrowed: false, requests: [] } };
    };

    before(async () => {
      await world.start();
      setDashboardRepository();
      await api.start(new AuthMiddleware(Logger.getInstance(), new AuthTokenService(SECRET, `${SECRET}-scoped`), () => ({}) as never));
    });
    after(async () => {
      await api.stop();
      await world.stop();
      setDashboardRepository();
    });
    beforeEach(() => {
      sinon.stub(DashboardsFeature, 'isOn').resolves(true);
      sight = new Map();
      api.answer = answer;
    });
    afterEach(() => sinon.restore());

    const newPerson = async (orgId: string, name: string, role?: 'member' | 'admin'): Promise<Named> => ({ ...(await world.newPerson(orgId, role, name)), name });
    const colleagues = async (n: number): Promise<Named[]> => {
      const orgId = await world.newOrg();
      const people: Named[] = [];
      while (people.length < n) people.push(await newPerson(orgId, word('person')));
      return people;
    };
    const as = (p: Person): Record<string, string> => bearer(session(p));
    const open = (p: Person, id: string): Promise<Answer> => api.call('GET', `/${id}?timezone=UTC`, as(p));
    const post = (p: Person, id: string, act: string, body?: unknown): Promise<Answer> => api.call('POST', `/${id}/${act}`, as(p), body);
    const make = async (p: Person, definition: Json): Promise<Json> => {
      const made = await api.call('POST', '', as(p), { definition });
      expect(made.status, made.text).to.equal(201);
      expect(made.body.sharingAvailable, 'what it answers to a new one').to.equal(true);
      return made.body as Json;
    };
    const share = async (p: Person, d: Json, ...people: Person[]): Promise<Json> => {
      const shared = await post(p, d.id, 'share', { version: d.version, shareRevision: d.shareRevision, people: people.map((q) => q.userId) });
      expect(shared.status, shared.text).to.equal(200);
      return shared.body as Json;
    };

    it(`tells nobody a key, a name, another reader or a word that is not theirs, in any answer, copy or line of the log (seed ${String(SEED)})`, async () => {
      const below = generator(SEED);
      const one = <T>(of: readonly T[]): T => of[below(of.length)]!;
      let copies = 0;
      for (let round = 0; round < ROUNDS; round += 1) {
        const people = await colleagues(5);
        const [ada, ...others] = people as [Named, ...Named[]];
        const keys: Key[] = Array.from({ length: 6 }, (_, i) => ({ kind: KINDS[i % 3]!, id: word('key'), name: word('called') }));
        sight = new Map(people.map((p) => [p.userId, new Map(keys.filter(() => below(2) === 0).map((k) => [k.id, k.name]))]));
        const queries: Json = {};
        const tiles: Json[] = [];
        for (let n = below(3); n >= 0; n -= 1) {
          const key = one(keys);
          const ids = keys.filter((k) => k.kind === key.kind && (k === key || below(2) === 0)).map((k) => k.id);
          const c = { [key.kind]: { ...(key.kind === 'person' ? { role: 'assignee' } : {}), ids } };
          // Only a person may stand below a "not" or an "or".
          const where = key.kind === 'person' ? one<Where>([c, { not: c }, { any_of: [TICKETS, c] }, { any_of: [c, { all_of: [TICKETS, TICKETS] }] }]) : c;
          const name = word('query');
          queries[name] = { where: [TICKETS, where] };
          tiles.push(tileOf(word('tile'), name));
        }
        const title = word('title');
        const d = await make(ada, definitionOf(title, queries, tiles));
        const readers = [others[0]!, ...others.slice(1).filter(() => below(3) > 0)];
        const { shareRevision } = await share(ada, d, ...readers);
        const words = [title, ...tiles.map((t) => t.title as string)];
        // Each call is a request of its own, so that it is known whose lines were read.
        const sent: string[] = [];
        const lines = captureLogRecords((line) => sent.includes(line.request_id as string));
        const asOwnRequest = (p: Person): Record<string, string> => {
          sent.push(newRequestId('sharing'));
          return { ...as(p), 'x-request-id': sent.at(-1)! };
        };
        const tell = (p: Person, act: string, body: unknown): Promise<Answer> => api.call('POST', `/${d.id as string}/${act}`, asOwnRequest(p), body);
        const look = (p: Person, id: string): Promise<Answer> => api.call('GET', `/${id}?timezone=UTC`, asOwnRequest(p));

        for (const p of people) {
          const relation = p === ada ? 'owner' : readers.includes(p) ? 'reader' : 'colleague';
          const may = sight.get(p.userId)!;
          const hidden = keys.filter((k) => !may.has(k.id));
          const toShare = { version: relation === 'owner' ? 9 : 1, shareRevision, people: [others[0]!.userId] };
          const answers: Record<string, Answer> = {
            open: await look(p, d.id),
            list: await api.call('GET', '', asOwnRequest(p)),
            results: await tell(p, 'results', { version: 1, timezone: 'UTC', tiles: ['t1'] }),
            'results of another version': await tell(p, 'results', { version: 9, timezone: 'UTC', tiles: ['t1'] }),
            copy: await tell(p, 'copy', { version: 1 }),
            'copy of another version': await tell(p, 'copy', { version: 9 }),
            'a share': await tell(p, 'share', toShare),
            'a share with nobody known': await tell(p, 'share', { version: 1, shareRevision, people: [NOBODY] }),
            'taking out, not confirmed': await tell(p, 'take-out-unseen', { version: 1, shareRevision }),
            'a save, not confirmed': await api.call('PUT', `/${d.id as string}`, asOwnRequest(p), { version: 1, shareRevision, definition: oneTile(TICKETS, word('new')) }),
          };
          for (const [what, { status, text, body }] of Object.entries(answers)) {
            const where = `round ${String(round)}, ${relation}, ${what}: ${String(status)} ${text}`;
            for (const k of hidden) expect(text, `a key they may not see: ${where}`).to.not.contain(k.id).and.not.contain(k.name);
            if (relation === 'owner') continue;
            for (const other of others) if (other !== p) expect(text, `another person: ${where}`).to.not.contain(other.userId).and.not.contain(other.name);
            expect(text, `the owner's id: ${where}`).to.not.contain(ada.userId);
            if (relation === 'colleague') {
              for (const w of [...words, ada.name, ...Object.keys(queries)]) expect(text, `a word of it: ${where}`).to.not.contain(w);
              if (what !== 'list') expect(status, where).to.equal(404);
            } else if (what !== 'copy') {
              for (const name of Object.keys(queries)) expect(text, `the name of a query: ${where}`).to.not.contain(name);
              if (what === 'open') expect([body.relation, 'readers' in body, 'shareRevision' in body], where).to.deep.equal(['reader', false, false]);
            }
          }
          if (relation === 'colleague') continue;
          const copy = answers.copy!;
          expect(copy.status, copy.text).to.equal(201);
          expect(copy.body.sharingAvailable, 'and to a copy').to.equal(true);
          copies += 1;
          const theirs = (await look(p, copy.body.id)).body.definition.queries as Json;
          expect(Object.values(theirs)).to.have.deep.members(keptBy(queries, may));
          for (const name of Object.keys(queries)) expect(copy.text, 'the name of a query, in the copy').to.not.contain(name);
          const kept = ((await world.stored()) as Json[]).flat(2).find((row) => String(row._id ?? row.id) === copy.body.id);
          expect(kept, 'the copy is kept').to.be.an('object');
          for (const k of hidden) expect(JSON.stringify(kept), 'a key in the kept copy').to.not.contain(k.id);
        }

        // The owner takes out what they cannot see themselves, and says yes to the readers.
        const taken = await tell(ada, 'take-out-unseen', { version: 1, shareRevision, confirmAudience: shareRevision });
        expect(taken.status, taken.text).to.equal(200);
        expect(keysOf((await look(ada, d.id)).body.definition.queries)).to.have.deep.members(keysOf(keptBy(queries, sight.get(ada.userId)!)));
        const secrets = [...keys.flatMap((k) => [k.id, k.name]), ...words, ...Object.keys(queries), ...people.map((p) => p.name)];
        for (const id of sent) expect(recordsOf(lines, id), `the lines of ${id}`).to.not.be.empty;
        const logged = lines.map((l) => inspect(l, { depth: null, maxArrayLength: null, maxStringLength: null, breakLength: Infinity }).toLowerCase());
        for (const line of logged) for (const s of secrets) expect(line, 'a line of the log').to.not.contain(s.toLowerCase());
        sinon.restore();
        sinon.stub(DashboardsFeature, 'isOn').resolves(true);
      }
      expect(copies).to.be.at.least(2 * ROUNDS);
    });

    it('knows a person however they are named, and refuses what names nobody', async () => {
      const [ada, bob] = (await colleagues(2)) as [Named, Named];
      const d = await make(ada, oneTile(TICKETS));
      const ask = (act: string, people: unknown, now: Json): Promise<Answer> => post(ada, d.id, act, { version: 1, shareRevision: now.shareRevision, people });
      const inCapitals = bob.userId.toUpperCase();
      const shared = await ask('share', [inCapitals, bob.userId], d);
      expect(shared.body.readers, shared.text).to.have.length(1);
      expect((await open(bob, d.id)).body.relation).to.equal('reader');
      const off = await ask('unshare', [inCapitals], shared.body);
      expect(off.body.readers, off.text).to.deep.equal([]);
      expect((await open(bob, d.id)).status).to.equal(404);

      await ask('share', [ada.userId], off.body);
      const own = (await open(ada, d.id)).body as Json;
      expect([own.relation, own.readers], 'the owner is no reader').to.deep.equal(['owner', []]);
      const refused: unknown[] = [
        [], null, 'x', [null], [{ type: 'user', id: bob.userId }], [''], ['a\u0000b'], [bob.userId, 7], { 0: bob.userId }, [{ $ne: null }],
        Array.from({ length: 101 }, () => world.newId()), Array(5000).fill(bob.userId),
      ];
      for (const people of refused) {
        const got = await ask('share', people, own);
        expect(got.status, `${JSON.stringify(people).slice(0, 60)}: ${got.text.slice(0, 200)}`).to.be.oneOf([400, 422]);
      }
      expect((await open(ada, d.id)).body.readers).to.deep.equal([]);
    });

    it('has room for a hundred readers; whoever is among them takes no second place', async () => {
      const [ada] = (await colleagues(1)) as [Named];
      const many: Named[] = [];
      while (many.length < 101) many.push(await newPerson(ada.orgId, 'Many'));
      const full = await share(ada, await make(ada, oneTile(TICKETS)), ...many.slice(0, 100));
      const add = (p: Person): Promise<Answer> => post(ada, full.id, 'share', { version: 1, shareRevision: full.shareRevision, people: [p.userId] });
      expect(refusalOf(await add(many[100]!))).to.include({ status: 409, reasonCode: 'too_many_readers' });
      expect((await add(many[0]!)).status).to.equal(200);
    });

    it('gives an administrator the number of readers and never a word; nobody else learns even that; one of two stops it', async () => {
      const [ada, bob, eve] = (await colleagues(3)) as [Named, Named, Named];
      const admin = await newPerson(ada.orgId, word('boss'), 'admin');
      const elsewhere = await newPerson(await world.newOrg(), 'Far', 'admin');
      const title = word('title');
      const d = await share(ada, await make(ada, oneTile(TICKETS, title)), bob, eve);
      const list = (p: Person, owner = ada.userId): Promise<Answer> => api.call('GET', `/admin/shared?owner=${owner}`, as(p));
      const seen = await list(admin);
      expect((seen.body.items as Json[]).map((i) => i.readers), seen.text).to.deep.equal([2]);
      for (const w of [title, bob.userId, eve.userId, bob.name, ada.name]) expect(seen.text).to.not.contain(w);
      expect((await list(elsewhere)).body.items).to.deep.equal([]);
      expect((await list(bob)).status).to.equal(403);
      expect((await list(admin, bob.userId)).text, 'somebody who shares nothing, like nobody').to.equal((await list(admin, NOBODY)).text);
      expect((await open(admin, d.id)).status, 'it gives them nothing to read').to.equal(404);
      expect((await post(elsewhere, d.id, 'admin-unshare')).status).to.equal(404);
      expect((await post(bob, d.id, 'admin-unshare')).status).to.equal(403);

      const both = await Promise.all([post(admin, d.id, 'admin-unshare'), post(admin, d.id, 'admin-unshare')]);
      expect(both.map((a) => a.status).sort()).to.deep.equal([200, 404]);
      const own = (await open(ada, d.id)).body as Json;
      expect([own.sharingStopped.by, own.readers]).to.deep.equal([admin.name, []]);
      const late = await post(ada, d.id, 'share', { version: 1, shareRevision: d.shareRevision, people: [bob.userId] });
      expect(late.status, 'an owner who has not read of it').to.equal(409);
    });

    it('makes one copy for one key; asked again when the copy would hold more, or for another dashboard, it refuses', async () => {
      const [ada, bob] = (await colleagues(2)) as [Named, Named];
      const d = await share(ada, await make(ada, oneTile(INSIDE)), bob);
      const keyed = { ...as(bob), 'idempotency-key': 'k' };
      const copy = (): Promise<Answer> => api.call('POST', `/${d.id as string}/copy`, keyed, { version: 1 });
      const five = await Promise.all(Array.from({ length: 5 }, copy));
      expect(new Set(five.map((a) => `${String(a.status)} ${a.body.id as string}`)).size, five.map((a) => a.text).join('\n')).to.equal(1);
      sight.set(bob.userId, new Map([['c-1', 'Shown']]));
      const later = await copy();
      expect(later.status, later.text).to.equal(422);
      expect((await api.call('POST', '', keyed, { definition: oneTile(TICKETS, 'Mine') })).status).to.equal(422);
      const owned = ((await api.call('GET', '', as(bob))).body.items as Json[]).filter((i) => i.id !== d.id);
      expect(owned.map((i) => i.id)).to.deep.equal([five[0]!.body.id]);
    });

    it('takes a yes for the readers it was given for, when keys are taken out as when it is saved', async () => {
      const [ada, bob, eve] = (await colleagues(3)) as [Named, Named, Named];
      const first = await share(ada, await make(ada, oneTile(INSIDE)), bob);
      const { shareRevision } = await share(ada, first, eve);
      const takeOut = (yes: object = {}): Promise<Answer> => post(ada, first.id, 'take-out-unseen', { version: 1, shareRevision, ...yes });
      const asked = await takeOut();
      expect(refusalOf(asked), asked.text).to.include({ status: 409, reasonCode: 'readers_see_changes' });
      expect(asked.text).to.not.contain('c-1').and.not.contain(bob.userId).and.not.contain(eve.name);
      for (const confirmAudience of [first.shareRevision, 0, 99]) expect((await takeOut({ confirmAudience })).status, String(confirmAudience)).to.equal(409);
      expect((await takeOut({ confirmAudience: shareRevision })).status).to.equal(200);
      expect((await open(bob, first.id)).text).to.not.contain('c-1');
    });
  });
}
