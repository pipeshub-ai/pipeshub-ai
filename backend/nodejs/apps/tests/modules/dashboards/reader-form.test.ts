import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { setDashboardRepository } from '../../../src/libs/repositories/dashboard';
import { openDashboard } from '../../../src/libs/repositories/dashboard/definition';
import { getUserRepository } from '../../../src/libs/repositories/user';
import { DashboardsFeature } from '../../../src/modules/dashboards/feature';
import { setPrincipalResolver } from '../../../src/modules/dashboards/principals';
import { DashboardsHttp, refusalOf, type Answer, type Json } from './support/dashboards-http';
import { ADA, as, DASHBOARD, dashboard, ORG, twoTiles, WORDS } from './support/fake-dashboards';

const BOB = '64f0c0ffee0000000000000f';
const EVE = '64f0c0ffee00000000000010';
/** What a reader must be told nowhere: ids of people, the key a tile names, names of queries, and who else reads it. */
const SENTINELS = [ADA, EVE, WORDS.query, WORDS.container, 'keyed-query', 'email@of.ada'];

describe('dashboards API: what a reader is given', () => {
  const api = new DashboardsHttp();
  /** Ada's, shared with Bob and Eve; handed to her once by somebody. */
  const stored = dashboard({
    definition: null,
    shares: [BOB, EVE].map((id) => ({ principal: { type: 'user' as const, id }, sharedBy: ADA, sharedAt: new Date('2026-05-02T00:00:00.000Z') })),
    ownedSince: new Date('2026-04-20T00:00:00.000Z'),
  });
  let shares: string[];
  let names: Record<string, string>;
  let stopped: { by: string; at: Date } | null;

  before(() => api.start());
  after(() => api.stop());
  beforeEach(() => {
    sinon.stub(DashboardsFeature, 'isOn').resolves(true);
    sinon.stub(getUserRepository(), 'getAuthSnapshot').resolves({ role: 'member' } as never);
    sinon.stub(getUserRepository(), 'listNamesByIds').callsFake(async (org, ids) => (org === ORG ? [{ _id: ADA, fullName: 'Ada Lovelace', email: 'email@of.ada' }, { _id: BOB, fullName: 'Bob' }].filter((u) => ids.includes(u._id)) : []));
    shares = [BOB, EVE];
    names = {};
    stopped = null;
    const d = { ...stored, definition: dashboard().definition };
    setDashboardRepository({
      findOpenable: async (who: { orgId: string; userId: string; principals?: Array<{ id: string }> }, id: string) => {
        const reads = who.userId === ADA || (who.principals ?? []).some((p) => shares.includes(p.id));
        return who.orgId === ORG && id === DASHBOARD && reads ? openDashboard({ ...d, sharingStopped: stopped }, who.userId) : null;
      },
    } as never);
    api.asked.length = 0;
    api.answer = ({ path, body }) =>
      path.endsWith('describe')
        ? {
            body: {
              tiles: body.definition.tiles.map((t: Json) => ({ tile: t.id, type: t.type, status: 'ok', namesNothingYouCanOpen: t.id === 't2', sentence: [{ text: 'inside something you can’t open', kind: 'plain' }] })),
              requests: [{ tiles: ['t1'], keyed: false }, { tiles: ['t2'], keyed: true }],
              names: [{ kind: 'container', id: WORDS.container, name: names[WORDS.container] ?? null }],
            },
          }
        : { body: { tiles: [{ tile: 't1', type: 'number', status: 'ok', reason: null, value: 2 }] } };
  });
  afterEach(() => {
    sinon.restore();
    setDashboardRepository();
    setPrincipalResolver();
  });

  const open = (userId = BOB, more: Record<string, unknown> = {}): Promise<Answer> => api.call('GET', `/${DASHBOARD}?timezone=UTC`, { ...as({ userId, ...more }), authorization: `Bearer of-${userId}` });
  const results = (userId = BOB): Promise<Answer> => api.call('POST', `/${DASHBOARD}/results`, { ...as({ userId }), authorization: `Bearer of-${userId}` }, { version: 3, timezone: 'UTC', tiles: ['t1'] });

  it('titles, types and words; no query, no key, no id of a person', async () => {
    const got = await open();
    expect(got.status, got.text).to.equal(200);
    for (const secret of SENTINELS) expect(got.text, secret).to.not.contain(secret);
    expect(Object.keys(got.body).sort()).to.deep.equal(['definition', 'description', 'id', 'owner', 'relation', 'savedAt', 'version']);
    expect(got.body).to.deep.include({ id: DASHBOARD, relation: 'reader', version: 3, owner: { name: 'Ada Lovelace', since: '2026-04-20T00:00:00.000Z' } });
    expect(got.body.definition.title).to.equal(twoTiles().title);
    expect(got.body.definition).to.have.all.keys('schemaVersion', 'title', 'layout', 'timezone', 'weekStartsOn', 'refreshSeconds', 'tiles');
    for (const t of got.body.definition.tiles) expect(t).to.have.all.keys('id', 'type', 'title', 'width');
    expect(got.body.description).to.have.all.keys('tiles', 'requests');
    expect(got.body.description.tiles[1].sentence[0].text, 'a hidden key is said, not left out').to.contain('can’t open');
  });

  it('the owner gets what they had, and that it is theirs', async () => {
    names = { [WORDS.container]: 'Launch' };
    const { body } = await open(ADA);
    expect(body.relation).to.equal('owner');
    expect(body.definition.queries).to.have.property(WORDS.query);
    expect(body).to.include({ shareRevision: 0 });
    // somebody who has left reads it no more, and has no name
    expect(body.readers.map((r: Json) => [r.id, r.name])).to.deep.equal([[BOB, 'Bob'], [EVE, null]]);
  });

  it('a reader’s numbers are their own: the stored definition, asked with their token', async () => {
    const got = await results();
    expect([got.status, got.body.tiles[0].value]).to.deep.equal([200, 2]);
    expect(api.asked.map((a) => a.headers.authorization)).to.deep.equal([`Bearer of-${BOB}`]);
    expect(api.asked[0]!.body.definition.queries).to.have.property(WORDS.query);
    for (const secret of SENTINELS) expect(got.text, secret).to.not.contain(secret);
  });

  it('a part that the query service adds reaches nobody it is shared with until it is named here', async () => {
    const later = { names: [{ id: WORDS.container }] };
    const said = { tile: 't1', type: 'number', status: 'ok', reason: null, sentence: [{ text: 'a', kind: 'plain' }] };
    const known = { ...said, value: 2 };
    api.answer = ({ path }) => ({
      body: path.endsWith('describe')
        ? { tiles: [{ ...known, ...later, sentence: [{ text: 'a', kind: 'plain', ...later }] }], requests: [{ tiles: ['t1'], keyed: false, ...later }], ...later }
        : { tiles: [{ ...known, ...later, sentence: [{ text: 'a', kind: 'plain', ...later }] }], now: 1, narrowed: false, ...later },
    });
    const [opened, counted] = [await open(), await results()];
    for (const got of [opened, counted]) expect(got.text).to.not.contain(WORDS.container);
    expect(counted.body).to.deep.equal({ tiles: [known], now: 1, narrowed: false });
    expect(opened.body.description).to.deep.equal({ tiles: [said], requests: [{ tiles: ['t1'], keyed: false }] });
  });

  it('nobody without a name is told of by their id: neither an owner who left nor the administrator who stopped it', async () => {
    (getUserRepository().listNamesByIds as sinon.SinonStub).resolves([]);
    stopped = { by: EVE, at: new Date('2026-05-03T00:00:00.000Z') };
    expect((await open()).body.owner.name).to.equal(null);
    expect((await open(ADA)).body.sharingStopped).to.deep.equal({ by: null, at: '2026-05-03T00:00:00.000Z' });
  });

  it('a token that may not read records gets titles and no words', async () => {
    const got = await open(BOB, { isOAuth: true, principalKind: 'human', oauthScopes: ['dashboard:read'], tokenClass: 'oauth' });
    expect([got.status, got.body.description, api.asked.length]).to.deep.equal([200, null, 0]);
  });

  it('no longer shared, never shared and missing: one answer, at the next request', async () => {
    expect((await open()).status).to.equal(200);
    shares = [EVE];
    const [closed, counted] = [refusalOf(await open()), refusalOf(await results())];
    const missing = refusalOf(await api.call('GET', '/64f0c0ffee0000000000dead?timezone=UTC', as({ userId: BOB })));
    const stranger = refusalOf(await open('64f0c0ffee0000000000beef'));
    expect([closed, counted, stranger]).to.deep.equal([missing, missing, missing]);
    expect(missing.status).to.equal(404);
  });

  describe('a report of it', () => {
    const MADE = '/api/v1/dashboard-reports';
    const report = (userId = BOB, version = 3): Promise<Answer> => api.call('POST', `/${DASHBOARD}/snapshots`, { ...as({ userId }), authorization: `Bearer of-${userId}` }, { version, timezone: 'UTC' });
    const made = { id: 'report-1', onlyForMaker: [] };

    it('is a reader’s own: counted with their token, and told without a word of the definition', async () => {
      api.answer = () => ({ status: 201, body: made });
      const got = await report();
      expect([got.status, got.body]).to.deep.equal([201, made]);
      expect(api.asked.map((a) => [a.path, a.headers.authorization, a.body])).to.deep.equal([[MADE, `Bearer of-${BOB}`, { definition: twoTiles(), timezone: 'UTC' }]]);
    });

    it('a refusal that quotes the definition reaches its owner alone', async () => {
      const refusal = { code: 'unknown_part', path: `queries.${WORDS.query}`, use: null };
      api.answer = () => ({ status: 400, body: { detail: `Not understood: ${WORDS.query}`, details: { reasonCode: 'definition_refused', refusal } } });
      const [reader, owner] = [await report(), await report(ADA)];
      expect(refusalOf(reader)).to.include({ status: 400, reasonCode: 'definition_refused' });
      for (const secret of SENTINELS) expect(reader.text, secret).to.not.contain(secret);
      expect(owner.text).to.contain(WORDS.query);
    });

    it('is made for nobody it is not shared with any more, and of no version but the one that was read', async () => {
      expect(refusalOf(await report(BOB, 2))).to.include({ status: 409, reasonCode: 'version_changed' });
      shares = [EVE];
      const missing = refusalOf(await api.call('GET', '/64f0c0ffee0000000000dead?timezone=UTC', as({ userId: BOB })));
      expect(refusalOf(await report())).to.deep.equal(missing);
      expect(api.asked).to.deep.equal([]);
    });
  });

  it('what stands for a person is looked up again at every request, and nothing of it stays', async () => {
    let circles = [{ type: 'user' as const, id: EVE }];
    const asked: string[] = [];
    setPrincipalResolver({ principalsOf: async ({ userId }) => (asked.push(userId), circles) });
    const stranger = '64f0c0ffee0000000000beef';
    expect((await open(stranger)).status).to.equal(200);
    circles = [];
    expect((await open(stranger)).status).to.equal(404);
    expect(asked).to.deep.equal([stranger, stranger]);
  });
});
