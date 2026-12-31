/**
 * Who may do what with a dashboard, with the real sign-in and a real store: every kind of token, state of the account and
 * route. The store is the caller's (`RoutesWorld`).
 */
import { randomUUID } from 'node:crypto';
import { expect } from 'chai';
import jwt from 'jsonwebtoken';
import sinon from 'sinon';
import { getDashboardRepository, MAX_DASHBOARDS, setDashboardRepository } from '../../../src/libs/repositories/dashboard';
import { AuthMiddleware } from '../../../src/libs/middlewares/auth.middleware';
import { AuthTokenService } from '../../../src/libs/services/authtoken.service';
import { Logger } from '../../../src/libs/services/logger.service';
import { DashboardsFeature } from '../../../src/modules/dashboards/feature';
import { captureLogRecords, newRequestId } from '../../helpers/log-capture';
import { DashboardsHttp, OPERATIONS, RawBody, refusalOf, type Answer } from '../../modules/dashboards/support/dashboards-http';
import { definition } from './dashboard.contract';

const SECRET = 'dashboards-access-matrix-secret-0123456789';
const seconds = (): number => Math.floor(Date.now() / 1000);

export interface Person {
  orgId: string;
  userId: string;
}

export interface RoutesWorld {
  store: string;
  start(): Promise<void>;
  stop(): Promise<void>;
  newId(): string;
  newOrg(): Promise<string>;
  newPerson(orgId: string): Promise<Person>;
  /** Makes the app whose own token acts as this person. */
  appOf(person: Person): Promise<void>;
  /** What can become of an account. */
  states: Record<string, (person: Person) => Promise<unknown>>;
  /** Kinds of token (`TOKENS`) that sign nobody in on this store, so that they get 401 where another gets 403. */
  unknownTokens?: string[];
  /** Everything kept of dashboards. */
  stored(): Promise<unknown>;
  /** Runs `fn` as this person, for a call that goes past the routes. */
  as<T>(person: Person, fn: () => Promise<T>): Promise<T>;
}

const session = ({ orgId, userId }: Person, extra: object = { tokenClass: 'session' }): string =>
  jwt.sign({ userId, orgId, email: `${userId}@example.com`, role: 'member', iat: seconds() - 60, sst: (seconds() - 60) * 1000, ...extra }, SECRET, { expiresIn: '1h' });
const oauth = ({ orgId, userId }: Person, scope: string, clientId = 'client-1', user = userId): string =>
  jwt.sign({ userId: user, orgId, iss: 'https://issuer.invalid', iat: seconds() - 60, exp: seconds() + 3600, jti: randomUUID(), scope, client_id: clientId, tokenType: 'oauth' }, SECRET);

type May = 'all' | 'reads' | 'reads without records' | 'nothing';
const BOTH = 'dashboard:read kb:read';
/** Every kind of token, and what one of a person in good standing may do. */
const TOKENS: Record<string, { of: (p: Person) => Record<string, string>; may: May }> = {
  'the app session': { of: (p) => bearer(session(p)), may: 'all' },
  'the app session, called by a tool': { of: (p) => ({ ...bearer(session(p)), 'x-pipeshub-mcp-relay': 'any' }), may: 'reads' },
  "a run's copy of the session": { of: (p) => bearer(session(p, { tokenClass: 'run' })), may: 'reads' },
  'a session of no class': { of: (p) => bearer(session(p, {})), may: 'reads' },
  'a personal token with both scopes': { of: (p) => bearer(`phpat_${oauth(p, BOTH, 'pat-1')}`), may: 'reads' },
  'an OAuth token with both scopes': { of: (p) => bearer(oauth(p, BOTH)), may: 'reads' },
  'an OAuth token that may not read records': { of: (p) => bearer(oauth(p, 'dashboard:read')), may: 'reads without records' },
  'an OAuth token with every other scope': { of: (p) => bearer(oauth(p, 'kb:read kb:write org:admin')), may: 'nothing' },
  "an app's own token": { of: (p) => bearer(oauth(p, BOTH, 'client-1', 'client-1')), may: 'nothing' },
  "a service account's token": { of: (p) => bearer(`phsvc_${oauth(p, BOTH, 'svc-system:1')}`), may: 'nothing' },
};
const bearer = (token: string): Record<string, string> => ({ authorization: `Bearer ${token}` });

export function describeDashboardRoutes(world: RoutesWorld): void {
  describe(`who may do what with a dashboard, on a real ${world.store}`, function () {
    this.timeout(120_000);
    const api = new DashboardsHttp();
    const make = (owner: Person, title: string): Promise<string> =>
      world.as(owner, async () => {
        const made = await getDashboardRepository().create({ owner, definition: definition(title) });
        if (typeof made === 'string') throw new Error(made);
        return made._id;
      });

    before(async () => {
      await world.start();
      setDashboardRepository();
      // The signature is checked; that the token is still stored is the OAuth provider's own test.
      const verified = { verifyAccessToken: async (token: string) => jwt.verify(token, SECRET) as never };
      const auth = new AuthMiddleware(Logger.getInstance(), new AuthTokenService(SECRET, `${SECRET}-scoped`), () => verified as never);
      await api.start(auth);
    });
    after(async () => {
      await api.stop();
      await world.stop();
      setDashboardRepository();
    });
    beforeEach(() => {
      sinon.stub(DashboardsFeature, 'isOn').resolves(true);
      api.asked.length = 0;
      api.answer = () => ({ body: { tiles: [{ tile: 't1', status: 'ok', value: 7 }], requests: [] } });
    });
    afterEach(() => sinon.restore());

    const ok = ({ status }: Answer): boolean => status >= 200 && status < 300;

    describe('a person in good standing', () => {
      for (const [name, { of, may }] of Object.entries(TOKENS))
        it(`${name}: ${may}`, async () => {
          const person = await world.newPerson(await world.newOrg());
          await world.appOf(person);
          for (const { method, path, body, write, records } of OPERATIONS(await make(person, 'Mine'), definition('New'))) {
            const before = await world.stored();
            const got = await api.call(method, path, of(person), body);
            const where = `${method} ${path}: ${got.text}`;
            const allowed = may === 'all' || (may !== 'nothing' && !write && !(records && may === 'reads without records'));
            expect(ok(got), where).to.equal(allowed);
            if (allowed) continue;
            const known = !world.unknownTokens?.includes(name);
            expect(got.status, where).to.equal(known ? 403 : 401);
            if (write && known) expect(got.body.error.code, where).to.equal('APP_SESSION_REQUIRED');
            expect(await world.stored(), where).to.deep.equal(before);
          }
          if (may === 'nothing') expect(api.asked, 'nothing was counted').to.deep.equal([]);
        });

      it('a token that may not read records opens a dashboard without what its tiles count', async () => {
        const person = await world.newPerson(await world.newOrg());
        const id = await make(person, 'Mine');
        const open = async (token: string): Promise<unknown> => (await api.call('GET', `/${id}?timezone=UTC`, TOKENS[token]!.of(person))).body.description;
        expect(await open('an OAuth token that may not read records')).to.equal(null);
        expect(api.asked).to.deep.equal([]);
        expect(await open('an OAuth token with both scopes')).to.have.property('tiles');
      });
    });

    describe('an account that is no longer in good standing', () => {
      for (const [state, become] of Object.entries(world.states))
        it(`${state}: nothing, with any token`, async () => {
          for (const [name, { of }] of Object.entries(TOKENS)) {
            const person = await world.newPerson(await world.newOrg());
            await world.appOf(person);
            const id = await make(person, 'Mine');
            await become(person);
            const before = await world.stored();
            for (const { method, path, body } of OPERATIONS(id, definition('New'))) {
              const got = await api.call(method, path, of(person), body);
              expect(got.status, `${name}, ${method} ${path}: ${got.text}`).to.be.oneOf([401, 403]);
            }
            expect(await world.stored(), name).to.deep.equal(before);
          }
          expect(api.asked, 'nothing was counted').to.deep.equal([]);
        });

      it('a token without a person or an organisation, a forged one and none: nothing', async () => {
        const person = await world.newPerson(await world.newOrg());
        const id = await make(person, 'Mine');
        const nobody: Record<string, string>[] = [
          {},
          bearer(jwt.sign({ ...person, role: 'member', tokenClass: 'session' }, 'another secret')),
          bearer(session({ orgId: person.orgId } as Person)),
          bearer(session({ userId: person.userId } as Person)),
        ];
        for (const [n, headers] of nobody.entries())
          for (const { method, path, body } of OPERATIONS(id, definition('New'))) {
            const got = await api.call(method, path, headers, body);
            expect(got.status, `${String(n)}, ${method} ${path}: ${got.text}`).to.equal(401);
          }
        expect(api.asked).to.deep.equal([]);
      });
    });

    it('a dashboard of somebody else, of another organisation, shared with the asker, missing, and no id: one answer, nothing changed or counted', async () => {
      const orgId = await world.newOrg();
      const [ada, bob, eve] = [await world.newPerson(orgId), await world.newPerson(orgId), await world.newPerson(await world.newOrg())];
      const shared = await make(bob, 'Shared by Bob');
      await world.as(bob, () => getDashboardRepository().setShares(bob, shared, { version: 1, shareRevision: 0 }, { add: [{ type: 'user', id: ada.userId }] }));
      const theirs = await make(bob, 'Of Bob');
      const ids = {
        "somebody else's": theirs,
        "another organisation's": await make(eve, 'Of Eve'),
        'shared with the asker': shared,
        missing: world.newId(),
        'no id': 'not-an-id',
        'twelve letters': 'abcdefghijkl',
        'in capitals': theirs.toUpperCase(),
        'percent-encoded': theirs.split('').map((c) => `%${c.charCodeAt(0).toString(16)}`).join(''),
        'a space after it': `${theirs}%20`,
        'five thousand letters': 'a'.repeat(5_000),
        'a property of every object': '__proto__',
        'an operator': encodeURIComponent('{"$ne":null}'),
      };
      const before = await world.stored();
      const answers = new Map<string, Set<string>>();
      for (const [which, id] of Object.entries(ids))
        for (const { method, path, body } of OPERATIONS(id, definition('New')).filter((o) => o.path.startsWith(`/${id}`))) {
          const got = await api.call(method, path, bearer(session(ada)), body);
          expect(got.status, `${which}: ${got.text}`).to.equal(404);
          const operation = `${method} ${path.replace(id, ':id')}`;
          answers.set(operation, (answers.get(operation) ?? new Set()).add(JSON.stringify(refusalOf(got))));
        }
      expect(answers.size).to.equal(4);
      for (const [operation, said] of answers) expect([...said], operation).to.have.length(1);
      expect(new Set([...answers.values()].flatMap((said) => [...said])).size, 'the same for every operation').to.equal(1);
      expect(await world.stored()).to.deep.equal(before);
      expect(api.asked).to.deep.equal([]);
      expect((await api.call('GET', '', bearer(session(ada)))).body.pagination.totalCount).to.equal(0);
    });

    it('is kept, found, opened, changed and deleted by its owner', async () => {
      const ada = await world.newPerson(await world.newOrg());
      const headers = bearer(session(ada));
      const words = 'a < b & "c" <b>bold</b> $title';
      const made = await api.call('POST', '', { ...headers, 'idempotency-key': 'k-1' }, { definition: definition(words) });
      expect([made.status, made.body.version, made.body.shareRevision, made.body.definition.title]).to.deep.equal([201, 1, 0, words]);
      const { id } = made.body;
      expect((await api.call('POST', '', { ...headers, 'idempotency-key': 'k-1' }, { definition: definition(words) })).body.id, 'sent again').to.equal(id);
      expect((await api.call('POST', '', { ...headers, 'idempotency-key': 'k-1' }, { definition: definition('Other') })).status).to.equal(422);
      const listed = await api.call('GET', '?search=B%20%26&page=1&limit=5', headers);
      expect(listed.body).to.deep.equal({
        items: [{ id, title: words, savedAt: made.body.savedAt }],
        pagination: { page: 1, limit: 5, totalCount: 1, totalPages: 1 },
      });
      const next = { ...made.body.definition, title: 'Second' };
      const saved = await api.call('PUT', `/${id}`, headers, { version: 1, shareRevision: 0, definition: next });
      expect([saved.status, saved.body.version, saved.body.definition.title]).to.deep.equal([200, 2, 'Second']);
      const late = await api.call('PUT', `/${id}`, headers, { version: 1, shareRevision: 0, definition: next });
      expect(refusalOf(late)).to.deep.include({ status: 409, reasonCode: 'version_changed' });
      const refused = await api.call('PUT', `/${id}`, headers, { version: 2, shareRevision: 0, definition: { ...next, layout: 'pile' } });
      expect(refusalOf(refused)).to.deep.include({ status: 400, reasonCode: 'definition_refused' });
      expect(refused.body.error.details.refusal).to.include({ path: 'layout' });
      const opened = await api.call('GET', `/${id}?timezone=Europe/Berlin`, headers);
      expect([opened.body.version, opened.body.definition]).to.deep.equal([2, saved.body.definition]);
      expect((await api.call('DELETE', `/${id}`, headers)).status).to.equal(204);
      expect((await api.call('DELETE', `/${id}`, headers)).status).to.equal(404);
      expect(await world.as(ada, () => getDashboardRepository().findOpenable(ada, id))).to.equal(null);
    });

    describe('at once', () => {
      const statuses = (answers: Answer[]): number[] => answers.map((a) => a.status).sort();
      const create = (p: Person, key?: string, title = 'Mine', more: Record<string, string> = {}): Promise<Answer> =>
        api.call('POST', '', { ...bearer(session(p)), ...(key === undefined ? {} : { 'idempotency-key': key }), ...more }, { definition: definition(title) });

      it('one key sent many times by two people: one dashboard each, said once each in the audit, and free again after a delete', async () => {
        const orgId = await world.newOrg();
        const people = [await world.newPerson(orgId), await world.newPerson(orgId)];
        const ours = newRequestId('one-key');
        const records = captureLogRecords((r) => String(r.request_id).startsWith(`${ours}-`));
        let sent = 0;
        const noted = (p: Person): Promise<Answer> => create(p, 'one-key', 'Mine', { 'x-request-id': `${ours}-${String((sent += 1))}` });
        const made = await Promise.all(people.flatMap((p) => Array.from({ length: 6 }, () => noted(p))));
        expect(new Set(statuses(made))).to.deep.equal(new Set([201]));
        const ids = [new Set(made.slice(0, 6).map((a) => a.body.id)), new Set(made.slice(6).map((a) => a.body.id))];
        expect(ids.map((s) => s.size)).to.deep.equal([1, 1]);
        const [first] = ids[0]!;
        expect(ids[1]!.has(first)).to.equal(false);
        // Of each person's six, one made it and the others say that it was there; nobody is told of another's key.
        for (const theirs of [made.slice(0, 6), made.slice(6)]) expect(theirs.filter((a) => a.body.repeated === true)).to.have.length(5);
        const third = await noted(await world.newPerson(orgId));
        expect(third.body).to.not.have.property('repeated');
        expect([...ids[0]!, ...ids[1]!]).to.not.include(third.body.id);
        expect(
          records
            .filter((r) => r.message === 'dashboard.create')
            .map((r) => r.target)
            .sort(),
        ).to.deep.equal([...ids[0]!, ...ids[1]!, third.body.id].sort());
        const mine = bearer(session(people[0]!));
        const other = await create(people[0]!, 'one-key', 'Other words');
        expect([other.status, other.text.includes('repeated')], 'the key of other words tells nothing').to.deep.equal([422, false]);
        expect((await create(people[0]!)).body, 'no key').to.not.have.property('repeated');
        for (const [method, path] of [['GET', ''], ['GET', `/${String(first)}?timezone=UTC`]] as const) expect((await api.call(method, path, mine)).text, 'only the answer to a save says it').to.not.include('repeated');
        expect((await api.call('PUT', `/${String(first)}`, mine, { version: 1, shareRevision: 0, definition: made[0]!.body.definition })).status).to.equal(200);
        expect((await create(people[0]!, 'one-key')).body, 'as it is now').to.include({ id: first, version: 2, repeated: true });
        expect((await api.call('DELETE', `/${String(first)}`, mine)).status).to.equal(204);
        const again = (await create(people[0]!, 'one-key')).body;
        expect(again.id).to.not.equal(first);
        expect(again).to.not.have.property('repeated');
      });

      it('two saves: one wins; a save beside a delete: never back', async () => {
        const ada = await world.newPerson(await world.newOrg());
        const headers = bearer(session(ada));
        for (let round = 0; round < 5; round += 1) {
          const made = await create(ada);
          const path = `/${String(made.body.id)}`;
          const save = (version: number): Promise<Answer> => api.call('PUT', path, headers, { version, shareRevision: 0, definition: made.body.definition });
          expect(statuses(await Promise.all([save(1), save(1)]))).to.deep.equal([200, 409]);
          const [removed, saved] = await Promise.all([api.call('DELETE', path, headers), save(2)]);
          expect(removed.status).to.equal(204);
          expect(saved.status).to.be.oneOf([200, 404]);
          expect((await api.call('GET', `${path}?timezone=UTC`, headers)).status).to.equal(404);
        }
      });

      it('several for the last place: one gets it', async () => {
        const ada = await world.newPerson(await world.newOrg());
        for (let made = 0; made < MAX_DASHBOARDS - 1; made += 20) await Promise.all(Array.from({ length: Math.min(20, MAX_DASHBOARDS - 1 - made) }, () => make(ada, 'One of many')));
        const got = await Promise.all(Array.from({ length: 4 }, () => create(ada)));
        expect(statuses(got)).to.deep.equal([201, 409, 409, 409]);
        const seen = new Set<string>();
        for (const page of [1, 2]) for (const { id } of (await api.call('GET', `?limit=100&page=${String(page)}`, bearer(session(ada)))).body.items as { id: string }[]) seen.add(id);
        expect(seen.size, 'no page repeats or misses one').to.equal(MAX_DASHBOARDS);
      });

      it('a person disabled while their tiles are counted is refused the next time', async () => {
        const ada = await world.newPerson(await world.newOrg());
        const id = await make(ada, 'Mine');
        const count = (): Promise<Answer> => api.call('POST', `/${id}/results`, bearer(session(ada)), { version: 1, timezone: 'UTC', tiles: ['t1'] });
        const answer = api.answer;
        api.answer = async (asked) => (await world.states.disabled!(ada), answer(asked));
        expect((await count()).status).to.equal(200);
        api.answer = answer;
        expect((await count()).status).to.be.oneOf([401, 403]);
      });
    });

    it('keeps hostile words as they were typed, and refuses hostile bodies with nothing stored', async () => {
      const ada = await world.newPerson(await world.newOrg());
      const headers = bearer(session(ada));
      const words = ["'; DROP TABLE dashboards; --", '$where', '{"$gt":""}', '%_\\', '<img src=x onerror=alert(1)>', '&lt;b&gt;', '😀 日本', '${7*7}', '.*'];
      for (const title of words) {
        const made = await api.call('POST', '', headers, { definition: definition(title) });
        expect([made.status, made.body.definition?.title], title).to.deep.equal([201, title]);
        const found = await api.call('GET', `?search=${encodeURIComponent(title)}`, headers);
        expect(
          (found.body.items as { title: string }[]).map((i) => i.title),
          title,
        ).to.deep.equal([title]);
      }
      const before = await world.stored();
      const fine = definition('Fine');
      const bodies = [
        '{"definition":{"__proto__":{}}}',
        '[]',
        'null',
        '{"definition":[]}',
        `{"definition":${'['.repeat(20_000)}${']'.repeat(20_000)}}`,
        JSON.stringify({ definition: { ...fine, title: 'x'.repeat(100_000) } }),
        JSON.stringify({ definition: { ...fine, title: 'a\u0000b' } }),
        JSON.stringify({ definition: { ...fine, title: '\u202Eabc' } }),
        JSON.stringify({ definition: { ...fine, orgId: 'x' } }),
      ];
      for (const body of bodies) expect((await api.call('POST', '', headers, new RawBody(body))).status, body.slice(0, 60)).to.be.oneOf([400, 413]);
      expect(await world.stored()).to.deep.equal(before);
    });
  });
}
