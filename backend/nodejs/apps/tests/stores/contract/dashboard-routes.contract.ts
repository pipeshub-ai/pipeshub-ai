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

export const SECRET = 'dashboards-access-matrix-secret-0123456789';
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
  newPerson(orgId: string, role?: 'member' | 'admin', name?: string): Promise<Person>;
  /** Takes the role of an administrator away, in the store alone. */
  demote(person: Person): Promise<unknown>;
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

export const session = ({ orgId, userId }: Person, extra: object = { tokenClass: 'session' }): string =>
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
export const bearer = (token: string): Record<string, string> => ({ authorization: `Bearer ${token}` });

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
    const share = (owner: Person, id: string, shareRevision: number, ...readers: Person[]): Promise<unknown> =>
      world.as(owner, () => getDashboardRepository().setShares(owner, id, { version: 1, shareRevision }, { add: readers.map((r) => ({ type: 'user', id: r.userId })) }));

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
          for (const { method, path, body, appOnly, records, sharing } of OPERATIONS(await make(person, 'Mine'), definition('New'))) {
            const before = await world.stored();
            const got = await api.call(method, path, of(person), body);
            const where = `${method} ${path}: ${got.text}`;
            const allowed = may === 'all' || (may !== 'nothing' && !appOnly && !(records && may === 'reads without records'));
            // What sharing answers depends on who else is there: the next table. Here only that the token is let through.
            if (allowed && sharing) expect(got.body.error?.code, where).to.not.equal('APP_SESSION_REQUIRED');
            else expect(ok(got), where).to.equal(allowed);
            if (allowed) continue;
            const known = !world.unknownTokens?.includes(name);
            expect(got.status, where).to.equal(known ? 403 : 401);
            if (appOnly && known) expect(got.body.error.code, where).to.equal('APP_SESSION_REQUIRED');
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

    describe('a shared dashboard, asked for in the app', () => {
      /** What each may do; the order is that of OPERATIONS. 409: allowed, but not from the state that was sent. */
      const COLUMNS = ['capabilities', 'list', 'create', 'preview', 'open', 'results', 'copy', 'take-out-unseen', 'versions', 'save', 'restore', 'share', 'unshare', 'admin-unshare', 'admin/shared', 'delete'];
      const RELATIONS: Record<string, number[]> = {
        'its owner': [200, 200, 201, 200, 200, 200, 201, 409, 200, 409, 409, 409, 409, 403, 403, 204],
        'a reader': [200, 200, 201, 200, 200, 200, 201, 404, 404, 404, 404, 404, 404, 403, 403, 404],
        'somebody it was shared with before': [200, 200, 201, 200, 404, 404, 404, 404, 404, 404, 404, 404, 404, 403, 403, 404],
        'a colleague': [200, 200, 201, 200, 404, 404, 404, 404, 404, 404, 404, 404, 404, 403, 403, 404],
        'an administrator': [200, 200, 201, 200, 404, 404, 404, 404, 404, 404, 404, 404, 404, 200, 200, 404],
        'an administrator who was demoted since signing in': [200, 200, 201, 200, 404, 404, 404, 404, 404, 404, 404, 404, 404, 403, 403, 404],
        'an administrator of another organisation': [200, 200, 201, 200, 404, 404, 404, 404, 404, 404, 404, 404, 404, 404, 200, 404],
        'an administrator who is its owner': [200, 200, 201, 200, 200, 200, 201, 409, 200, 409, 409, 409, 409, 200, 200, 204],
      };
      for (const [relation, wanted] of Object.entries(RELATIONS))
        it(`${relation}: ${COLUMNS.map((c, i) => `${c} ${String(wanted[i])}`).join(', ')}`, async () => {
          const got: number[] = [];
          for (let n = 0; n < COLUMNS.length; n += 1) {
            // a new world for each cell, so that no operation meets what the one before it left
            const orgId = await world.newOrg();
            const [reader, former, colleague] = [await world.newPerson(orgId), await world.newPerson(orgId), await world.newPerson(orgId)];
            const owner = await world.newPerson(orgId, relation.endsWith('its owner') && relation !== 'its owner' ? 'admin' : 'member');
            const id = await make(owner, 'Shared');
            await share(owner, id, 0, reader, former);
            await world.as(owner, () => getDashboardRepository().setShares(owner, id, { version: 1, shareRevision: 1 }, { remove: [{ type: 'user', id: former.userId }] }));
            const demoted = await world.newPerson(orgId, 'admin');
            await world.demote(demoted);
            const who: Record<string, Person> = {
              'its owner': owner, 'a reader': reader, 'somebody it was shared with before': former, 'a colleague': colleague,
              'an administrator': await world.newPerson(orgId, 'admin'), 'an administrator who was demoted since signing in': demoted,
              'an administrator of another organisation': await world.newPerson(await world.newOrg(), 'admin'), 'an administrator who is its owner': owner,
            };
            const before = await world.stored();
            const { method, path, body } = OPERATIONS(id, definition('New'), colleague.userId)[n]!;
            // whoever was demoted comes with the token they got as an administrator
            const token = session(who[relation]!, { tokenClass: 'session', ...(relation.includes('demoted') && { role: 'admin' }) });
            const answer = await api.call(method, path, bearer(token), body);
            got.push(answer.status);
            if (answer.status >= 400) expect(await world.stored(), `${method} ${path}`).to.deep.equal(before);
            if (path.startsWith('/admin/')) expect(answer.text).to.not.contain('Shared"');
          }
          expect(Object.fromEntries(COLUMNS.map((c, i) => [c, got[i]]))).to.deep.equal(Object.fromEntries(COLUMNS.map((c, i) => [c, wanted[i]])));
        });

      it('shares, asks before new words, unshares; an administrator stops it, and the owner is told who did', async () => {
        const orgId = await world.newOrg();
        const [ada, bob, admin] = [await world.newPerson(orgId), await world.newPerson(orgId), await world.newPerson(orgId, 'admin')];
        const id = await make(ada, 'Agreed');
        const as = (p: Person) => bearer(session(p));
        const post = (p: Person, act: string, body?: object): Promise<Answer> => api.call('POST', `/${id}/${act}`, as(p), body);
        const shared = await post(ada, 'share', { version: 1, shareRevision: 0, people: [bob.userId] });
        expect([shared.status, shared.body.readers.map((r: { id: string; name: string }) => [r.id, r.name])], shared.text).to.deep.equal([200, [[bob.userId, 'Person']]]);
        const read = async (): Promise<Answer> => api.call('GET', `/${id}?timezone=UTC`, as(bob));
        expect((await read()).body.definition.title).to.equal('Agreed');
        const save = (more: object = {}): Promise<Answer> => api.call('PUT', `/${id}`, as(ada), { version: 1, shareRevision: 1, definition: definition('New words'), ...more });
        expect(refusalOf(await save())).to.include({ status: 409, reasonCode: 'readers_see_changes' });
        expect((await read()).body.definition.title).to.equal('Agreed');
        expect((await save({ confirmAudience: 1 })).status).to.equal(200);
        expect((await read()).body.definition.title).to.equal('New words');
        expect((await api.call('GET', '', as(bob))).body.items.map((i: Record<string, unknown>) => [i.id, i.relation, i.owner, i.readers])).to.deep.equal([[id, 'reader', { name: 'Person' }, undefined]]);
        const seen = await api.call('GET', `/admin/shared?owner=${ada.userId}`, as(admin));
        expect(seen.body.items.map((i: Record<string, unknown>) => [i.id, i.readers])).to.deep.equal([[id, 1]]);
        expect(seen.text).to.not.contain('New words').and.not.contain(bob.userId);
        const stopped = await post(admin, 'admin-unshare');
        expect([stopped.status, stopped.body]).to.deep.equal([200, { id, readersRemoved: 1 }]);
        expect((await read()).status).to.equal(404);
        expect((await post(admin, 'admin-unshare')).status, 'nobody reads it any more').to.equal(404);
        const own = (await api.call('GET', `/${id}?timezone=UTC`, as(ada))).body;
        expect([own.sharingStopped.by, own.readers]).to.deep.equal(['Person', []]);
        const again = await post(ada, 'share', { version: 2, shareRevision: own.shareRevision, people: [bob.userId] });
        expect([again.status, again.body.sharingStopped]).to.deep.equal([200, null]);
        const none = await post(ada, 'share', { version: 2, shareRevision: again.body.shareRevision, people: [world.newId()] });
        expect(refusalOf(none)).to.include({ status: 422, reasonCode: 'not_members' });
        expect((await post(ada, 'unshare', { version: 2, shareRevision: again.body.shareRevision, people: [bob.userId] })).body.readers).to.deep.equal([]);
      });
    });

    it('a dashboard of somebody else, of another organisation, no longer shared, missing, and no id: one answer, nothing changed or counted', async () => {
      const orgId = await world.newOrg();
      const [ada, bob, eve] = [await world.newPerson(orgId), await world.newPerson(orgId), await world.newPerson(await world.newOrg())];
      const shared = await make(bob, 'Shared by Bob');
      await share(bob, shared, 0, ada);
      await world.as(bob, () => getDashboardRepository().setShares(bob, shared, { version: 1, shareRevision: 1 }, { remove: [{ type: 'user', id: ada.userId }] }));
      const theirs = await make(bob, 'Of Bob');
      const ids = {
        "somebody else's": theirs,
        "another organisation's": await make(eve, 'Of Eve'),
        'no longer shared with the asker': shared,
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
        for (const { method, path, body } of OPERATIONS(id, definition('New'), bob.userId).filter((o) => o.path.startsWith(`/${id}`) && o.sharing !== 'admin')) {
          const got = await api.call(method, path, bearer(session(ada)), body);
          expect(got.status, `${which}: ${got.text}`).to.equal(404);
          const operation = `${method} ${path.replace(id, ':id')}`;
          answers.set(operation, (answers.get(operation) ?? new Set()).add(JSON.stringify(refusalOf(got))));
        }
      expect(answers.size).to.equal(10);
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
        items: [{ id, title: words, savedAt: made.body.savedAt, relation: 'owner', readers: 0 }],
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

    it('brings a version back only after a yes when others read it, and keeps its versions from them', async () => {
      const orgId = await world.newOrg();
      const [ada, bob] = [await world.newPerson(orgId), await world.newPerson(orgId)];
      const id = await make(ada, 'Agreed');
      const as = (p: Person) => bearer(session(p));
      const first = (await api.call('GET', `/${id}?timezone=UTC`, as(ada))).body.definition;
      expect((await api.call('PUT', `/${id}`, as(ada), { version: 1, shareRevision: 0, definition: { ...first, title: 'New words', timezone: 'Europe/Berlin', weekStartsOn: 'sunday' } })).status).to.equal(200);
      expect((await api.call('POST', `/${id}/share`, as(ada), { version: 2, shareRevision: 0, people: [bob.userId] })).status).to.equal(200);
      const read = async (): Promise<unknown> => (await api.call('GET', `/${id}?timezone=UTC`, as(bob))).body.definition.title;
      const back = (more: object = {}): Promise<Answer> => api.call('POST', `/${id}/restore`, as(ada), { version: 2, shareRevision: 1, restore: 1, ...more });
      for (const more of [{}, { confirmAudience: 0 }]) expect(refusalOf(await back(more))).to.include({ status: 409, reasonCode: 'readers_see_changes' });
      const { details } = (await back()).body.error as { details: { changes: unknown } };
      expect(details.changes).to.deep.equal([{ tile: null, parts: ['timezone', 'title', 'weekStartsOn'], title: 'Agreed', timezone: 'viewer', weekStartsOn: 'monday' }]);
      expect(await read()).to.equal('New words');
      expect((await back({ confirmAudience: 1 })).status).to.equal(200);
      expect(await read()).to.equal('Agreed');
      expect((await api.call('GET', `/${id}/versions`, as(bob))).status).to.equal(404);
    });

    it('says what its versions were, and brings one back as the next one', async () => {
      const ada = await world.newPerson(await world.newOrg());
      const headers = bearer(session(ada));
      const { body: made } = await api.call('POST', '', headers, { definition: definition('First') });
      const path = `/${String(made.id)}`;
      const { body: second } = await api.call('PUT', path, headers, { version: 1, shareRevision: 0, definition: { ...made.definition, title: 'Second' } });
      const versions = async (): Promise<unknown> => (await api.call('GET', `${path}/versions`, headers)).body;
      expect(await versions()).to.deep.equal({
        items: [
          { version: 2, title: 'Second', savedAt: second.savedAt },
          { version: 1, title: 'First', savedAt: made.savedAt },
        ],
      });
      const restore = (body: object): Promise<Answer> => api.call('POST', `${path}/restore`, headers, body);
      expect(refusalOf(await restore({ version: 1, shareRevision: 0, restore: 1 })), 'seen before the last save').to.deep.include({ status: 409, reasonCode: 'version_changed' });
      for (const never of [0, 3, 999]) expect(refusalOf(await restore({ version: 2, shareRevision: 0, restore: never })), String(never)).to.deep.include({ status: 409, reasonCode: 'version_not_kept' });
      for (const wrong of [-1, 1.5, '1', null, undefined]) expect((await restore({ version: 2, shareRevision: 0, restore: wrong })).status, String(wrong)).to.equal(400);
      const back = await restore({ version: 2, shareRevision: 0, restore: 1 });
      expect([back.status, back.body.version, back.body.definition]).to.deep.equal([200, 3, made.definition]);
      expect(((await versions()) as { items: { version: number; title: string }[] }).items.map((v) => [v.version, v.title])).to.deep.equal([[3, 'First'], [2, 'Second'], [1, 'First']]);
      const both = await Promise.all([restore({ version: 3, shareRevision: 0, restore: 2 }), restore({ version: 3, shareRevision: 0, restore: 2 })]);
      expect(both.map((a) => a.status).sort(), 'two at once: one wins').to.deep.equal([200, 409]);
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
