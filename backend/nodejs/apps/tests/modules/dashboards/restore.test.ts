import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { setDashboardRepository } from '../../../src/libs/repositories/dashboard';
import { readStored } from '../../../src/modules/dashboards/contract/reader';
import { DashboardsFeature } from '../../../src/modules/dashboards/feature';
import { DashboardsHttp, refusalOf, type Answer } from './support/dashboards-http';
import { ADA, as, DASHBOARD, dashboard, oneDashboard, stubPeople, twoTiles } from './support/fake-dashboards';

describe('dashboards API: bringing a version back', () => {
  let api: DashboardsHttp;
  beforeEach(async () => {
    stubPeople();
    sinon.stub(DashboardsFeature, 'isOn').resolves(true);
    api = new DashboardsHttp();
    await api.start();
  });
  afterEach(async () => {
    await api.stop();
    sinon.restore();
    setDashboardRepository();
  });
  const restore = (more = {}): Promise<Answer> => api.call('POST', `/${DASHBOARD}/restore`, as(), { version: 3, shareRevision: 0, restore: 1, ...more });

  it('is refused for one with a tile of a newer version, which would be lost: nothing is saved', async () => {
    const stored = twoTiles() as { tiles: object[] };
    const newer = readStored({ ...stored, tiles: [...stored.tiles, { id: 't3', type: 'map' }] });
    expect(newer.unsupported.size).to.equal(1);
    const saveVersion = sinon.spy(async () => dashboard());
    setDashboardRepository({ ...oneDashboard(), findVersion: async () => newer, saveVersion } as never);
    expect(refusalOf(await restore())).to.deep.include({ status: 409, reasonCode: 'newer_version' });
    expect(saveVersion.called).to.equal(false);
  });

  it('saves the version as it was kept, from the state the person saw', async () => {
    const kept = readStored(twoTiles('As it was'));
    const saveVersion = sinon.spy(async () => dashboard({ version: 4, definition: kept }));
    setDashboardRepository({ ...oneDashboard(), findVersion: async () => kept, saveVersion } as never);
    expect((await restore()).status).to.equal(200);
    expect(saveVersion.firstCall.args.slice(2)).to.deep.equal([{ version: 3, shareRevision: 0 }, kept.data, false]);
    expect(api.asked, 'nothing is counted').to.deep.equal([]);
  });

  it('asks before other people read it, and takes a yes for the readers who were named only', async () => {
    const kept = readStored(twoTiles('As it was'));
    const saveVersion = sinon.stub().resolves({ unconfirmed: [{ tile: null, parts: ['title'] }], readers: 2 });
    setDashboardRepository({ ...oneDashboard(), findVersion: async () => kept, saveVersion } as never);
    const refused = await restore();
    expect(refusalOf(refused)).to.deep.include({ status: 409, reasonCode: 'readers_see_changes' });
    expect((refused.body.error as { details: unknown }).details).to.deep.include({ readers: 2, shareRevision: 0, changes: [{ tile: null, parts: ['title'], title: 'As it was' }] });
    await restore({ confirmAudience: 1 });
    await restore({ confirmAudience: 0 });
    expect(saveVersion.args.map((args) => args[4])).to.deep.equal([false, false, true]);
  });

  it('is for its owner alone: a reader is told what a stranger is', async () => {
    const answers = [];
    for (const found of [null, { relation: 'reader', dashboard: dashboard({ ownerUserId: ADA.replace(/.$/, '0') }) }]) {
      setDashboardRepository({ ...oneDashboard(), findOpenable: async () => found, findVersion: async () => null, history: async () => [] } as never);
      answers.push(refusalOf(await restore()), refusalOf(await api.call('GET', `/${DASHBOARD}/versions`, as())));
    }
    expect(answers[0]).to.deep.include({ status: 404 });
    for (const answer of answers) expect(answer).to.deep.equal(answers[0]);
  });
});
