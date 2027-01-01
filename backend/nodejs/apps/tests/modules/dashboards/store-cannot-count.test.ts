import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { setDashboardRepository } from '../../../src/libs/repositories/dashboard';
import { getUserRepository } from '../../../src/libs/repositories/user';
import { DashboardsFeature } from '../../../src/modules/dashboards/feature';
import { DashboardsHttp } from './support/dashboards-http';
import { as, DASHBOARD, oneDashboard, twoTiles } from './support/fake-dashboards';

/** What the query service says on a graph store that does not serve the record query. */
const cannot = { status: 'unsupported', reason: 'store_cannot_answer' };
const counted = { tile: 't1', type: 'number', ...cannot, value: null };

describe('dashboards API: a graph store that cannot count', () => {
  const api = new DashboardsHttp();
  before(() => api.start());
  after(() => api.stop());
  beforeEach(() => {
    sinon.stub(DashboardsFeature, 'isOn').resolves(true);
    sinon.stub(getUserRepository(), 'getAuthSnapshot').resolves({ role: 'member' } as never);
    setDashboardRepository(oneDashboard());
    api.answer = () => ({ body: { tiles: [{ tile: 't1', ...cannot }], requests: [], names: [] } });
  });
  afterEach(() => {
    sinon.restore();
    setDashboardRepository();
  });

  it('capabilities say so, with the reason', async () => {
    const got = await api.call('GET', '/capabilities', as());
    expect([got.status, got.body]).to.deep.equal([200, { available: false, reasons: ['store_cannot_answer'] }]);
  });

  it('a dashboard still opens, and each tile says why it has no number', async () => {
    const got = await api.call('GET', `/${DASHBOARD}?timezone=UTC`, as());
    expect(got.status).to.equal(200);
    expect(JSON.stringify(got.body)).to.contain('store_cannot_answer');
  });

  it('results and a preview go through as they came: no number, no error', async () => {
    api.answer = () => ({ body: { tiles: [counted] } });
    const results = await api.call('POST', `/${DASHBOARD}/results`, as(), { version: 3, timezone: 'UTC', tiles: ['t1'] });
    const preview = await api.call('POST', '/preview', as(), { definition: twoTiles(), timezone: 'UTC', tiles: ['t1'] });
    for (const got of [results, preview]) expect([got.status, got.body.tiles]).to.deep.equal([200, [counted]]);
  });
});
