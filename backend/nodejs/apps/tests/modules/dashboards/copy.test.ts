import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { setDashboardRepository, type DashboardDto, type NewDashboard } from '../../../src/libs/repositories/dashboard';
import { openDashboard } from '../../../src/libs/repositories/dashboard/definition';
import { KEY_CONDITIONS } from '../../../src/modules/dashboards/contract/generated/enums';
import { checkStored, readStored, type DefinitionData } from '../../../src/modules/dashboards/contract/reader';
import { DashboardsFeature } from '../../../src/modules/dashboards/feature';
import { sightOf, withoutUnseen } from '../../../src/modules/dashboards/services/key-sight';
import { DashboardsHttp, refusalOf, type Answer, type Json, type TileAnswer } from './support/dashboards-http';
import { ADA, as, DASHBOARD, dashboard, stubPeople, twoTiles, WORDS } from './support/fake-dashboards';

const BOB = '64f0c0ffee0000000000000f';
const COPY = '64f0c0ffee00000000000011';
/** What each of the two queries asks, by the names a copy gives them: that of the first tile is q1. */
const named = (keyed: Json): Json => ({ q1: (twoTiles().queries as Json)[WORDS.query], q2: { where: [{ container: keyed }] } });

describe('dashboards API: a copy of what somebody shared', () => {
  const api = new DashboardsHttp();
  let stored: DashboardDto;
  let made: NewDashboard[];
  let shown: string | null;
  /** Who may open it now, besides its owner. */
  let readers: string[];
  let removed: string[];

  before(() => api.start());
  after(() => api.stop());
  beforeEach(() => {
    sinon.stub(DashboardsFeature, 'isOn').resolves(true);
    stubPeople();
    stored = dashboard({ shares: [{ principal: { type: 'user', id: BOB }, sharedBy: ADA, sharedAt: new Date() }] });
    made = [];
    shown = null;
    readers = [BOB];
    removed = [];
    const openable = (who: { userId: string }, id: string): boolean => id === DASHBOARD && [ADA, ...readers].includes(who.userId);
    setDashboardRepository({
      findOpenable: async (who: { userId: string }, id: string) => (openable(who, id) ? openDashboard(stored, who.userId) : null),
      holdOpenable: async (who: { userId: string }, id: string) => (openable(who, id) ? stored.version : null),
      remove: async (_who: unknown, id: string) => (removed.push(id), true),
      create: async (input: NewDashboard) => {
        made.push(input);
        const { tiles, ...rest } = input.definition as Json;
        return dashboard({ _id: COPY, ownerUserId: input.owner.userId, version: 1, definition: checkStored({ ...rest, tiles: tiles.map((t: Json, n: number) => ({ ...t, id: `t${String(n + 1)}` })) }) });
      },
    } as never);
    api.asked.length = 0;
    api.answer = () => ({ body: { tiles: [], requests: [], names: [{ kind: 'container', id: WORDS.container, name: shown }] } });
  });
  afterEach(() => {
    sinon.restore();
    setDashboardRepository();
  });

  const copy = (more: Json = {}, who: Json = { userId: BOB }, id = DASHBOARD): Promise<Answer> =>
    api.call('POST', `/${id}/copy`, { ...as(who), authorization: 'Bearer of-bob', 'idempotency-key': 'copy-1' }, { version: 3, ...more });

  it('is the copier’s own, with the mark where a key was that they cannot see', async () => {
    const got = await copy();
    expect(got.status, got.text).to.equal(201);
    expect(made).to.have.length(1);
    expect(made[0]).to.deep.include({ owner: { orgId: stored.orgId, userId: BOB }, repeatKey: 'copy-1' });
    const { tiles, ...sent } = made[0]!.definition as Json;
    expect(sent.queries).to.deep.equal(named({ removed: true }));
    expect(tiles.map((t: Json) => t.query)).to.deep.equal(['q1', 'q2']);
    expect(tiles.map((t: Json) => 'id' in t), 'a new dashboard gives its own ids').to.deep.equal([false, false]);
    expect(got.body).to.deep.include({ id: COPY, relation: 'owner', version: 1, withheld: null });
    expect(got.body.definition.queries).to.deep.equal(named({ removed: true }));
    expect(got.text).to.not.contain(WORDS.container).and.not.contain(ADA);
    expect(api.asked.map((a) => [a.path, a.headers.authorization])).to.deep.equal([['/api/v1/dashboard-tiles/describe', 'Bearer of-bob']]);
  });

  it('keeps a key that they can see', async () => {
    shown = 'Launch';
    const got = await copy();
    expect(got.body.definition).to.deep.equal({ ...twoTiles(), queries: named({ ids: [WORDS.container] }), tiles: (twoTiles().tiles as Json[]).map((t, n) => ({ ...t, query: `q${String(n + 1)}` })) });
    expect(got.body.withheld).to.equal(null);
  });

  it('tells no name the author gave a query: its owner is never asked about those', async () => {
    const got = await copy();
    expect(got.text).to.not.contain(WORDS.query);
    expect(JSON.stringify(made)).to.not.contain(WORDS.query).and.not.contain('keyed');
  });

  describe('that is under way when access ends', () => {
    const ends: Record<string, () => void> = {
      'they are taken off': () => { readers = []; },
      'it was saved meanwhile': () => { stored = { ...stored, version: 4 }; },
    };
    for (const [how, end] of Object.entries(ends))
      it(`${how} while the query service is asked: no copy`, async () => {
        const answer = api.answer;
        api.answer = (asked) => (end(), answer(asked));
        const got = refusalOf(await copy());
        expect(got.status).to.equal(how.startsWith('they') ? 404 : 409);
        if (got.status === 404) expect(got).to.deep.equal(refusalOf(await copy({}, { userId: BOB }, '64f0c0ffee0000000000dead')));
        expect(made).to.deep.equal([]);
      });
  });

  it('a refusal of the query service reaches a reader as its code alone, and the owner whole', async () => {
    const path = `queries.${WORDS.query}.where[0].field`;
    const refusals: TileAnswer[] = [
      { status: 400, body: { detail: `The query ${WORDS.query} is wrong.`, details: { reasonCode: 'definition_refused', refusal: { code: 'unknown_part', path } } } },
      { status: 422, body: { detail: [{ loc: ['body', 'definition', WORDS.query], msg: `Not a field of ${WORDS.query}`, type: 'value_error' }] } },
      { status: 429, body: { detail: `Too many of ${WORDS.query}.`, details: { reasonCode: 'too_many_requests' } }, headers: { 'retry-after': '7' } },
    ];
    for (const refusal of refusals) {
      api.answer = () => refusal;
      const asks = (who: Json): Array<Promise<Answer>> => [
        copy({}, who),
        api.call('GET', `/${DASHBOARD}?timezone=UTC`, as(who)),
        api.call('POST', `/${DASHBOARD}/results`, as(who), { version: 3, timezone: 'UTC', tiles: ['t1'] }),
      ];
      for (const ask of asks({ userId: BOB })) expect((await ask).text).to.not.contain(WORDS.query);
      const [copied] = await Promise.all(asks({ userId: BOB }));
      if (refusal.status !== 422) expect(refusalOf(copied!)).to.include({ status: refusal.status, reasonCode: (refusal.body as Json).details.reasonCode });
      if (refusal.status === 429) expect(copied!.headers['retry-after']).to.equal('7');
      if (refusal.status === 400) for (const ask of asks({ userId: ADA })) expect(refusalOf(await ask).details).to.deep.equal({ refusal: { code: 'unknown_part', path } });
    }
  });

  it('is not made when nobody can say what they see, and never without the filter', async () => {
    for (const answer of [{ dropped: true }, { status: 503, body: {} }, { body: { tiles: [], requests: [] } }] as TileAnswer[]) {
      api.answer = () => answer;
      expect((await copy()).status).to.equal(503);
    }
    expect(made).to.deep.equal([]);
  });

  it('copies the words they were shown, of a dashboard they can open and this version can read', async () => {
    expect(refusalOf(await copy({ version: 2 }))).to.include({ status: 409, reasonCode: 'version_changed' });
    const missing = refusalOf(await copy({}, { userId: BOB }, '64f0c0ffee0000000000dead'));
    expect(missing.status).to.equal(404);
    expect(refusalOf(await copy({}, { userId: '64f0c0ffee0000000000beef' }))).to.deep.equal(missing);
    const whole = stored;
    for (const definition of [null, readStored({ ...twoTiles(), tiles: [...(twoTiles().tiles as Json[]), { id: 't3', type: 'map', title: 'New' }] })]) {
      stored = { ...whole, definition };
      expect(refusalOf(await copy())).to.include({ status: 409, reasonCode: 'newer_version' });
    }
    expect(made).to.deep.equal([]);
  });

  it('takes no definition, owner or title from the body', async () => {
    for (const more of [{ definition: twoTiles() }, { owner: ADA }, { title: 'x' }, { version: undefined }]) expect((await copy(more)).status, JSON.stringify(more)).to.equal(400);
  });
});

describe('what a copy leaves out', () => {
  const data = (where: Json[]): DefinitionData => ({ ...twoTiles(), queries: { q: { where } } }) as unknown as DefinitionData;
  const nothingSeen = (kind: string) => sightOf({ tiles: [], requests: [], names: [{ kind, id: 'k', name: null }] } as never);

  it('every kind of condition that names something by its key, wherever it stands', () => {
    for (const kind of KEY_CONDITIONS) {
      const role = kind === 'person' ? { role: 'owner' } : {};
      const key = { [kind]: { ...role, ids: ['k'] } };
      const gone = { [kind]: { ...role, removed: true } };
      for (const around of [(c: Json) => c, (c: Json) => ({ not: c }), (c: Json) => ({ any_of: [{ field: 'labels', in: ['a'] }, { all_of: [c] }] })])
        expect(withoutUnseen(data([around(key)]), nothingSeen(kind))?.queries.q, JSON.stringify(around(key))).to.deep.equal({ where: [around(gone)] });
    }
  });

  it('not somebody they are shown who has no name to show', () => {
    const where = [{ person: { role: 'owner', ids: ['k'] } }];
    const sight = sightOf({ tiles: [], requests: [], names: [{ kind: 'person', id: 'k', name: '' }] } as never);
    expect(withoutUnseen(data(where), sight)?.queries.q).to.deep.equal({ where });
  });

  it('a condition it does not know stays as it is, and one that lost a key before keeps the mark', () => {
    const where = [{ later: { ids: ['x'], how: 'any' } }, { container: { ids: ['k'], removed: true } }, { parent: { removed: true } }];
    expect(withoutUnseen(data(where), nothingSeen('container'))?.queries.q).to.deep.equal({ where: [where[0], { container: { removed: true } }, where[2]] });
  });
});
