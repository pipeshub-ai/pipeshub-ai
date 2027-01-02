import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { setDashboardRepository } from '../../../src/libs/repositories/dashboard';
import { setItemPinRepository } from '../../../src/libs/repositories/item-pin';
import { checkStored } from '../../../src/modules/dashboards/contract/reader';
import { PROBE } from '../../../src/modules/dashboards/controller/dashboards.controller';
import { DashboardsFeature } from '../../../src/modules/dashboards/feature';
import { DESCRIBE_WAIT_MS, TILE_WAIT_MS } from '../../../src/modules/dashboards/services/tile-service';
import { MemoryPins } from '../pins/support/memory-pins';
import { DashboardsHttp, OPERATIONS, RawBody, refusalOf, type Answer, type Json, type TileAnswer } from './support/dashboards-http';
import { ADA, as, DASHBOARD, dashboard, oneDashboard, ORG, twoTiles, stubPeople, WORDS } from './support/fake-dashboards';

/** What draws the tiles, for whoever cannot be shown the keys. */
const withoutQueries = Object.fromEntries(
  Object.entries({ ...twoTiles(), tiles: (twoTiles().tiles as Json[]).map((t) => Object.fromEntries(Object.entries(t).filter(([part]) => part !== 'query'))) }).filter(([part]) => part !== 'queries'),
);

describe('dashboards API: what is counted', () => {
  const api = new DashboardsHttp();
  before(() => api.start());
  after(() => api.stop());
  beforeEach(() => {
    sinon.stub(DashboardsFeature, 'isOn').resolves(true);
    stubPeople();
    setDashboardRepository(oneDashboard());
    api.asked.length = 0;
    api.answer = () => ({ body: { tiles: [] } });
  });
  afterEach(() => {
    sinon.restore();
    setDashboardRepository();
  });

  const ask = { version: 3, timezone: 'Europe/Berlin', tiles: ['t1'] };
  const results = (body: Json = ask, id = DASHBOARD): Promise<Answer> => api.call('POST', `/${id}/results`, { ...as(), authorization: 'Bearer of-ada' }, body);

  it('asks for the stored definition with the token of the person, and gives the answer as it came', async () => {
    const answer = { tiles: [{ tile: 't1', status: 'ok', reason: null, value: 7, later: { part: 1 } }], now: 1, timezone: 'Europe/Berlin', narrowed: false };
    api.answer = () => ({ body: answer });
    const got = await results({ ...ask, pageMarks: [{ tile: 't1', mark: 'wQEO-_on1=' }], followUp: true, askedByPerson: true });
    expect([got.status, got.body]).to.deep.equal([200, answer]);
    expect(api.asked).to.have.length(1);
    expect(api.asked[0]!.path).to.equal('/api/v1/dashboard-tiles/evaluate');
    expect(api.asked[0]!.headers.authorization).to.equal('Bearer of-ada');
    expect(api.asked[0]!.body).to.deep.equal({
      definition: twoTiles(), dashboardId: DASHBOARD, timezone: 'Europe/Berlin', tiles: ['t1'],
      pageMarks: [{ tile: 't1', mark: 'wQEO-_on1=' }], followUp: true, askedByPerson: true,
    });
  });

  it('refuses a definition, a person, a filter or anything else beside the question', async () => {
    const more: Json[] = [{ definition: twoTiles() }, { userId: ADA }, { orgId: ORG }, { filters: {} }, { draft: true }, { dashboardId: 'x' }, { tiles: [] }, { tiles: [0] }, { tiles: 't1' }, { version: '3' }, { timezone: '' }, { followUp: 'yes' }];
    for (const extra of more) expect((await results({ ...ask, ...extra })).status, JSON.stringify(extra)).to.equal(400);
    expect(api.asked).to.deep.equal([]);
  });

  it('refuses numbers and keys that the stores would answer each in its own way', async () => {
    const list = sinon.spy(oneDashboard().list);
    setDashboardRepository({ ...oneDashboard(), list } as never);
    for (const query of ['limit=0', 'limit=-1', 'limit=101', 'limit=1.5', 'limit=x', 'page=0', 'page=1.5', 'page=99999', `search=${'x'.repeat(201)}`, 'search=%00', 'sort=x'])
      expect((await api.call('GET', `?${query}`, as())).status, query).to.equal(400);
    for (const version of [-1, 1.5, 2 ** 40]) {
      expect((await results({ ...ask, version })).status, String(version)).to.equal(400);
      for (const seen of [{ version, shareRevision: 0 }, { version: 3, shareRevision: version }])
        expect((await api.call('PUT', `/${DASHBOARD}`, as(), { ...seen, definition: twoTiles() })).status, JSON.stringify(seen)).to.equal(400);
    }
    for (const key of ['', ' ', 'k'.repeat(129), 'a b'])
      expect((await api.call('POST', '', { ...as(), 'idempotency-key': key }, { definition: twoTiles() })).status, `key ${key}`).to.equal(400);
    expect(list.called).to.equal(false);
  });

  it('looks for the words of a title as they were typed', async () => {
    const list = sinon.stub().resolves({ rows: [], total: 0 });
    setDashboardRepository({ ...oneDashboard(), list } as never);
    const words = ['x > y', 'a < b', 'Tom & Jerry', '"quoted"', "it's", '<b>', 'onboarding=2026'];
    for (const search of words) expect((await api.call('GET', `?search=${encodeURIComponent(search)}`, as())).status, search).to.equal(200);
    expect(list.args.map(([, query]) => (query as { search: string }).search)).to.deep.equal(words);
  });

  it('a save that changes what readers read asks first, with the new words and how many they are', async () => {
    const saveVersion = sinon.stub();
    setDashboardRepository({ ...oneDashboard(), saveVersion } as never);
    const [first, second] = twoTiles().tiles as Json[];
    const definition = { ...twoTiles('New title'), tiles: [{ ...first, title: 'Late' }, { ...second, id: undefined, title: 'Added' }] };
    const save = (more: Json = {}): Promise<Answer> => api.call('PUT', `/${DASHBOARD}`, as(), { version: 3, shareRevision: 7, definition, ...more });
    saveVersion.resolves({ unconfirmed: [{ tile: null, parts: ['title'] }, { tile: 't1', parts: ['title'] }, { tile: 't9', parts: ['added'] }, { tile: 't2', parts: ['removed'] }], readers: 3 });
    api.answer = ({ body }) => ({ body: { tiles: body.definition.tiles.map((t: Json, place: number) => ({ tile: t.id ?? place, status: 'ok', sentence: [{ text: `words of ${String(t.title)}`, kind: 'plain' }] })) } });
    const got = refusalOf(await save());
    expect(got).to.include({ status: 409, reasonCode: 'readers_see_changes' });
    expect(got.details).to.deep.equal({
      readers: 3,
      shareRevision: 7,
      changes: [
        { tile: null, parts: ['title'], title: 'New title' },
        { tile: 't1', parts: ['title'], title: 'Late', sentence: [{ text: 'words of Late', kind: 'plain' }] },
        { tile: 1, parts: ['added'], title: 'Added', sentence: [{ text: 'words of Added', kind: 'plain' }] },
        { tile: 't2', parts: ['removed'] },
      ],
    });
    expect(api.asked[0]?.body).to.include({ draft: true });
    api.answer = () => ({ status: 503, body: { detail: 'x', details: { reasonCode: 'unavailable' } } });
    const without = refusalOf(await save());
    expect(without, 'asked all the same when nobody can say the words').to.include({ status: 409, reasonCode: 'readers_see_changes' });
    expect(without.details.changes[1]).to.deep.equal({ tile: 't1', parts: ['title'], title: 'Late' });
    // the yes counts only for the readers it was given for
    saveVersion.resolves(dashboard());
    for (const confirmAudience of [undefined, 6, 7]) await save(confirmAudience === undefined ? {} : { confirmAudience });
    expect(saveVersion.args.slice(-3).map((a) => a[4])).to.deep.equal([false, false, true]);
  });

  it('says that a person has as many dashboards as they can', async () => {
    setDashboardRepository({ ...oneDashboard(), create: async () => 'too-many' } as never);
    const got = refusalOf(await api.call('POST', '', as(), { definition: twoTiles() }));
    expect(got).to.include({ status: 409, reasonCode: 'too_many_dashboards' });
    expect(got.message).to.contain('200');
  });

  it('counts nothing for an old version, or for one this version cannot read', async () => {
    expect(refusalOf(await results({ ...ask, version: 2 }))).to.include({ status: 409, reasonCode: 'version_changed' });
    setDashboardRepository(oneDashboard(dashboard({ definition: null })));
    expect(refusalOf(await results())).to.include({ status: 409, reasonCode: 'newer_version' });
    const opened = await api.call('GET', `/${DASHBOARD}?timezone=UTC`, as());
    expect(opened.body).to.include({ version: 3, definition: null, description: null });
    expect(api.asked).to.deep.equal([]);
  });

  it('opens a dashboard with what its tiles count in words', async () => {
    const description = { tiles: [{ tile: 't1', status: 'ok' }], requests: [{ tiles: ['t1'], keyed: false }], names: [{ kind: 'container', id: WORDS.container, name: 'Launch' }] };
    api.answer = () => ({ body: description });
    const got = await api.call('GET', `/${DASHBOARD}?timezone=Europe/Berlin`, as());
    expect(got.body).to.deep.equal({
      id: DASHBOARD, relation: 'owner', version: 3, shareRevision: 0, sharingAvailable: true, definition: twoTiles(), withheld: null, description, readers: [], sharingStopped: null, ownedSince: null,
      savedAt: '2026-05-01T10:00:00.000Z', createdAt: '2026-04-01T10:00:00.000Z',
    });
    expect(api.asked[0]).to.deep.include({ path: '/api/v1/dashboard-tiles/describe', body: { definition: twoTiles(), timezone: 'Europe/Berlin' } });
    expect((await api.call('GET', `/${DASHBOARD}`, as())).status, 'whose day it is must be said').to.equal(400);
  });

  it('opens a dashboard while nothing can be counted: its own words, and that the rest cannot be read now', async () => {
    const open = (): Promise<Answer> => api.call('GET', `/${DASHBOARD}?timezone=UTC`, as());
    const away: Array<[TileAnswer, string]> = [
      [{ dropped: true }, 'unavailable'],
      [{ status: 503, body: { detail: 'secret host' } }, 'unavailable'],
      [{ status: 500, body: { detail: 'secret host' } }, 'unavailable'],
      [{ status: 404, body: { detail: 'Not Found' } }, 'unavailable'],
      [{ status: 204 }, 'unavailable'],
      [{ status: 202, body: { tiles: [] } }, 'unavailable'],
      [{ body: 'text' }, 'unavailable'],
      [{ body: new RawBody('<html>secret host</html>') }, 'unavailable'],
      [{ body: new RawBody('{"tiles": [') }, 'unavailable'],
      [{ status: 429, body: { detail: 'Too many.', details: { reasonCode: 'too_many_requests' } }, headers: { 'retry-after': '7' } }, 'too_many_requests'],
    ];
    for (const [answer, reason] of away) {
      api.answer = () => answer;
      const got = await open();
      expect([got.status, got.body.definition, got.body.description, got.body.descriptionReason], JSON.stringify(answer)).to.deep.equal([200, withoutQueries, null, reason]);
      expect(got.body.withheld, 'nobody could say what they see').to.equal('unknown');
      expect(got.text).to.not.contain('secret host');
    }
    expect(api.asked, 'asked once each').to.have.length(away.length);
    api.answer = () => ({ status: 401, body: { detail: 'No.' } });
    expect((await open()).status, 'a refusal of the person stays one').to.equal(401);
    api.answer = () => ({ body: { tiles: [] } });
    expect((await open()).body).to.not.have.property('descriptionReason');
  });

  it('keeps the words as they were typed when the address has a slash too many', async () => {
    const saved: unknown[] = [];
    const store = oneDashboard();
    setDashboardRepository({ ...store, saveVersion: async (...args: Parameters<typeof store.saveVersion>) => (saved.push(args[3]), store.saveVersion(...args)) } as never);
    const definition = twoTiles('a < b & "c" <b>');
    for (const path of [`/${DASHBOARD}`, `//${DASHBOARD}`]) expect((await api.call('PUT', path, as(), { version: 3, shareRevision: 0, definition })).status, path).to.equal(200);
    expect(saved).to.deep.equal([definition, definition]);
  });

  it('takes nothing beside what a create, a save and a preview are made of', async () => {
    const write = { create: sinon.spy(), saveVersion: sinon.spy() };
    setDashboardRepository({ ...oneDashboard(), ...write } as never);
    const definition = twoTiles();
    for (const [method, path, body] of [['POST', '', { definition }], ['PUT', `/${DASHBOARD}`, { version: 3, shareRevision: 0, definition }], ['POST', '/preview', { definition, timezone: 'UTC' }]] as const)
      for (const extra of [{ draft: false }, { orgId: ORG }, { ownerUserId: ADA }]) expect((await api.call(method, path, as(), { ...body, ...extra })).status, `${method} ${path} ${JSON.stringify(extra)}`).to.equal(400);
    expect([write.create.called, write.saveVersion.called, api.asked.length]).to.deep.equal([false, false, 0]);
  });

  it('saves over the state that was seen, both numbers of it, and lists the page that was asked for', async () => {
    const [saveVersion, list] = [sinon.stub().resolves('conflict'), sinon.stub().resolves({ rows: [], total: 45 })];
    setDashboardRepository({ ...oneDashboard(), saveVersion, list } as never);
    expect((await api.call('PUT', `/${DASHBOARD}`, as(), { version: 3, shareRevision: 7, definition: twoTiles() })).status).to.equal(409);
    expect(saveVersion.firstCall.args[2]).to.deep.equal({ version: 3, shareRevision: 7 });
    const got = await api.call('GET', '?page=3&limit=20', as());
    expect(list.firstCall.args[1]).to.include({ skip: 40, limit: 20 });
    expect(got.body.pagination).to.deep.equal({ page: 3, limit: 20, totalCount: 45, totalPages: 3 });
  });

  it('previews a draft as it was written: in words, or the tiles that are named', async () => {
    const draft = { title: 'a < b <b>', constructor: 'x', tiles: [{ type: 'number' }] };
    expect((await api.call('POST', '/preview', as(), { definition: draft, timezone: 'UTC' })).status).to.equal(200);
    expect((await api.call('POST', '/preview', as(), { definition: draft, timezone: 'UTC', tiles: [0, 't1'], followUp: true })).status).to.equal(200);
    expect(api.asked.map(({ path, body }) => [path, body])).to.deep.equal([
      ['/api/v1/dashboard-tiles/describe', { definition: draft, timezone: 'UTC', draft: true }],
      ['/api/v1/dashboard-tiles/evaluate', { definition: draft, timezone: 'UTC', draft: true, tiles: [0, 't1'], followUp: true }],
    ]);
  });

  it('says whether anything can be counted for this person, and why not', async () => {
    checkStored(PROBE);
    const capabilities = async (): Promise<unknown> => (await api.call('GET', '/capabilities', as())).body;
    api.answer = () => ({ body: { tiles: [{ tile: 't1', status: 'ok' }] } });
    expect(await capabilities()).to.deep.equal({ available: true, reasons: [] });
    api.answer = () => ({ body: { tiles: [{ tile: 't1', status: 'unsupported', reason: 'limited_to_folders' }] } });
    expect(await capabilities()).to.deep.equal({ available: false, reasons: ['limited_to_folders'] });
  });

  describe('when the query service refuses', () => {
    const refusal = { code: 'not_canonical', path: 'queries.?.where[0].field', use: 'labels' };
    for (const [status, reasonCode, details] of [[400, 'definition_refused', { refusal }], [400, 'page_mark_refused', undefined], [413, 'too_large', undefined]] as const)
      it(`${status} ${reasonCode}: the sentence, the code and the details go through`, async () => {
        api.answer = () => ({ status, body: { detail: 'As it was said.', details: { reasonCode, ...details } } });
        const got = refusalOf(await results());
        expect(got).to.include({ status, message: 'As it was said.', reasonCode });
        expect(got.details).to.deep.equal(details);
      });

    it('429: is not asked again, and says when to', async () => {
      api.answer = () => ({ status: 429, body: { detail: 'Too many.', details: { reasonCode: 'too_many_requests' } }, headers: { 'retry-after': '7' } });
      const got = await results();
      expect(refusalOf(got)).to.include({ status: 429, message: 'Too many.', reasonCode: 'too_many_requests' });
      expect(got.headers['retry-after']).to.equal('7');
      expect(api.asked).to.have.length(1);
    });

    it('its failure, its own switch and an answer that is none are "try again", never "no such dashboard"', async () => {
      const answers: Array<[number, unknown]> = [[503, { detail: 'secret host', details: { reasonCode: 'unavailable' } }], [404, { detail: 'Not Found' }], [204, undefined], [202, { tiles: [] }], [200, 'text'], [200, null], [200, {}], [200, { tiles: 'x' }], [200, new RawBody('<html>secret host</html>')]];
      for (const [status, body] of answers) {
        api.answer = () => ({ status, body });
        const got = await results();
        expect(got.status, `${String(status)} ${JSON.stringify(body)}`).to.equal(503);
        expect(got.text).to.not.contain('secret host');
        expect((await api.call('GET', '/capabilities', as())).status).to.equal(503);
      }
      api.answer = () => ({ status: 500, body: { detail: 'secret host' } });
      const broken = await results();
      expect(broken.status).to.equal(502);
      expect(broken.text).to.not.contain('secret host');
      expect(api.asked, 'nothing was asked twice').to.have.length(2 * answers.length + 1);
    });

    it('a connection that ends without an answer: nothing is asked twice, for the count may have run', async () => {
      let drops = 0;
      api.answer = () => ((drops += 1) === 1 ? { dropped: true } : { body: { tiles: [] } });
      const got = refusalOf(await results());
      expect(got.status).to.equal(503);
      expect(api.asked).to.have.length(1);
    });

    it('a service that is not there is tried once: the page says so at once and asks again itself', async () => {
      const refused = Object.assign(new TypeError('fetch failed'), { cause: Object.assign(new Error('refused'), { code: 'ECONNREFUSED' }) });
      const tried = sinon.stub(globalThis, 'fetch').rejects(refused);
      expect((await results()).status).to.equal(503);
      expect(tried.callCount).to.equal(1);
    });

    it('waits longer than its longest answer to each question, and gives up in the end: soon where a page waits to be shown', async () => {
      const waited: number[] = [];
      const timeout = AbortSignal.timeout.bind(AbortSignal);
      sinon.stub(AbortSignal, 'timeout').callsFake((ms) => {
        waited.push(ms);
        return timeout(20);
      });
      // Frozen: it takes the question and never answers.
      api.answer = () => new Promise(() => undefined);
      const draft = { definition: twoTiles(), timezone: 'UTC' };
      // Counting takes the service up to 20 s, saying what is counted 3 s.
      expect((await results()).status).to.equal(504);
      expect((await api.call('POST', '/preview', as(), { ...draft, tiles: ['t1'] })).status).to.equal(504);
      expect(waited.splice(0)).to.deep.equal([TILE_WAIT_MS, TILE_WAIT_MS]);
      expect(TILE_WAIT_MS).to.be.at.least(21_000).and.at.most(60_000);
      const opened = await api.call('GET', `/${DASHBOARD}?timezone=UTC`, as());
      expect([opened.status, opened.body.definition, opened.body.descriptionReason]).to.deep.equal([200, withoutQueries, 'unavailable']);
      expect((await api.call('GET', '/capabilities', as())).status).to.equal(504);
      expect((await api.call('POST', '/preview', as(), draft)).status).to.equal(504);
      expect(waited).to.deep.equal([DESCRIBE_WAIT_MS, DESCRIBE_WAIT_MS, DESCRIBE_WAIT_MS]);
      expect(DESCRIBE_WAIT_MS).to.be.at.least(5_000).and.at.most(7_000);
    });
  });

  it('no answer may be kept by a browser or a proxy, whatever it is', async () => {
    const calls = OPERATIONS(DASHBOARD, twoTiles());
    for (const headers of [as(), {}, as({ isOAuth: true, principalKind: 'human', oauthScopes: [] })])
      for (const { method, path, body } of [...calls, { method: 'GET', path: '/nobody?timezone=UTC', body: undefined }, { method: 'POST', path: `/${DASHBOARD}/results`, body: {} }]) {
        const got = await api.call(method, path, headers, body);
        expect(got.headers['cache-control'], `${method} ${path} ${String(got.status)}`).to.equal('no-store');
      }
  });

  it("deleting one changes nobody's pins: a gap in a list would tell the others that it was deleted, not closed to them", async () => {
    const pins = new MemoryPins();
    setItemPinRepository(pins);
    for (const userId of [ADA, '64f0c0ffee0000000000000c']) await pins.pin({ orgId: ORG, userId }, { kind: 'dashboard', id: DASHBOARD }, { hidden: [], unread: [] });
    expect((await api.call('DELETE', `/${DASHBOARD}`, as())).status).to.equal(204);
    expect(pins.rows.map((r) => r.id)).to.deep.equal([DASHBOARD, DASHBOARD]);
    setItemPinRepository();
  });

  it('nor the refusal of a body that cannot be read, which comes before the routes', async () => {
    const [malformed, tooLarge] = [new RawBody('{"definition":'), new RawBody(JSON.stringify({ definition: 'x'.repeat(10 * 1024 * 1024) }))];
    for (const { method, path } of OPERATIONS(DASHBOARD, twoTiles()).filter(({ body }) => body !== undefined))
      for (const [body, status] of [[malformed, 400], [tooLarge, 413]] as const) {
        const got = await api.call(method, path, as(), body);
        expect([got.status, got.headers['cache-control']], `${method} ${path}`).to.deep.equal([status, 'no-store']);
      }
  });

  it('keeps no answer itself: each question is counted again, as whoever asks', async () => {
    let n = 0;
    api.answer = () => ({ body: { tiles: [{ tile: 't1', value: (n += 1) }] } });
    const ask1 = (token: string): Promise<Answer> => api.call('POST', `/${DASHBOARD}/results`, { ...as(), authorization: token }, ask);
    const got = [await ask1('Bearer a'), await ask1('Bearer a'), await ask1('Bearer b')];
    expect(got.map((g) => g.body.tiles[0].value)).to.deep.equal([1, 2, 3]);
    expect(api.asked.map((a) => a.headers.authorization)).to.deep.equal(['Bearer a', 'Bearer a', 'Bearer b']);
  });
});
