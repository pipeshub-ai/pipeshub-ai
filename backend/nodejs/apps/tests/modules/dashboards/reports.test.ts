import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { setDashboardRepository } from '../../../src/libs/repositories/dashboard';
import { getUserRepository } from '../../../src/libs/repositories/user';
import { DashboardsFeature } from '../../../src/modules/dashboards/feature';
import { MAKE_WAIT_MS, SHOW_WAIT_MS } from '../../../src/modules/dashboards/services/report-service';
import { captureLogRecords, newRequestId, recordsOf } from '../../helpers/log-capture';
import { schemaErrors } from '../ai_mode/support/spec-schemas';
import { ARTIFACTS_API_PREFIX, DashboardsHttp, refusalOf, type Answer, type Json } from './support/dashboards-http';
import { ADA, as, DASHBOARD, dashboard, oneDashboard, ORG, twoTiles, WORDS } from './support/fake-dashboards';

const PROGRAM = { isOAuth: true, principalKind: 'human', tokenClass: 'oauth', oauthScopes: ['kb:read', 'connector:read'] };

describe('dashboards API: reports', () => {
  const api = new DashboardsHttp();
  before(() => api.start());
  after(() => api.stop());
  let isOn: sinon.SinonStub;
  beforeEach(() => {
    isOn = sinon.stub(DashboardsFeature, 'isOn').resolves(true);
    sinon.stub(getUserRepository(), 'getAuthSnapshot').resolves({ role: 'member' } as never);
    setDashboardRepository(oneDashboard());
    api.asked.length = 0;
  });
  afterEach(() => {
    sinon.restore();
    setDashboardRepository();
  });
  const signedIn = { ...as(), authorization: 'Bearer of-ada' };
  const make = (body: Json = { version: 3, timezone: 'Europe/Berlin' }, headers = signedIn, id = DASHBOARD): Promise<Answer> => api.call('POST', `/${id}/snapshots`, headers, body);
  const show = (id = 'report-1', headers: Record<string, string> = signedIn): Promise<Answer> => api.call('GET', `/${id}/report`, headers, undefined, ARTIFACTS_API_PREFIX);

  describe('making one', () => {
    const made = { id: 'report-1', onlyForMaker: [{ tile: 't1', reason: 'zero' }, { tile: null, reason: 'no_records' }] };
    beforeEach(() => {
      api.answer = () => ({ status: 201, body: made });
    });

    it('sends the stored definition with the token of the person, once', async () => {
      const got = await make();
      expect([got.status, got.body]).to.deep.equal([201, made]);
      expect(schemaErrors('DashboardSnapshot', got.body)).to.equal(null);
      expect(api.asked.map((a) => [a.path, a.headers.authorization, a.body])).to.deep.equal([
        ['/api/v1/dashboard-reports', 'Bearer of-ada', { definition: twoTiles(), timezone: 'Europe/Berlin' }],
      ]);
    });

    it('takes nothing beside the version and the zone, and asks nothing for a dashboard that is not theirs or has changed', async () => {
      for (const more of [{ definition: twoTiles() }, { userId: ADA }, { orgId: ORG }, { title: 'x' }, { version: '3' }, { timezone: '' }])
        expect((await make({ version: 3, timezone: 'UTC', ...more })).status, JSON.stringify(more)).to.equal(400);
      expect(refusalOf(await make(undefined, signedIn, 'nobody'))).to.include({ status: 404 });
      expect(refusalOf(await make({ version: 2, timezone: 'UTC' }))).to.include({ status: 409, reasonCode: 'version_changed' });
      setDashboardRepository(oneDashboard(dashboard({ definition: null })));
      expect(refusalOf(await make())).to.include({ status: 409, reasonCode: 'newer_version' });
      expect(api.asked).to.deep.equal([]);
    });

    it('says why none was made, and never "no such dashboard" for a switch that is off there', async () => {
      const refusals: Array<[number, unknown, number, string]> = [
        [409, { detail: 'Too many.', details: { reasonCode: 'too_many_records' } }, 409, 'too_many_records'],
        [409, { detail: 'Changed.', details: { reasonCode: 'records_changed' } }, 409, 'records_changed'],
        [429, { detail: 'Busy.', details: { reasonCode: 'too_many_requests' } }, 429, 'too_many_requests'],
        [404, { detail: 'Not Found' }, 503, 'unavailable'],
        [201, 'text', 503, 'unavailable'],
        [200, made, 503, 'unavailable'],
        [503, { detail: 'secret host', details: { reasonCode: 'unavailable' } }, 503, 'unavailable'],
      ];
      for (const [status, body, want, reasonCode] of refusals) {
        api.answer = () => ({ status, body });
        const got = await make();
        expect(refusalOf(got), JSON.stringify(body)).to.include({ status: want, reasonCode });
        expect(got.text).to.not.contain('secret host');
      }
      expect(api.asked, 'nothing was asked twice').to.have.length(refusals.length);
    });
  });

  describe('opening one', () => {
    const report = {
      id: 'report-1', own: false, title: WORDS.title, layout: 'grid', madeAt: 1_781_000_000_000, timezone: 'UTC', onlyForMaker: [], namesUnread: true,
      tiles: [{ tile: 't1', type: 'bar', status: 'ok', reason: null, groups: [{ key: 'u1', count: 2, label: null, nameUnread: true }] }],
    };
    beforeEach(() => {
      api.answer = () => ({ body: report });
    });

    it('gives it as it came, for the token of the person, and lets nobody keep it', async () => {
      const got = await show();
      expect([got.status, got.body, got.headers['cache-control']]).to.deep.equal([200, report, 'no-store']);
      expect(schemaErrors('DashboardReport', got.body)).to.equal(null);
      expect(api.asked.map((a) => [a.path, a.headers.authorization])).to.deep.equal([['/api/v1/dashboard-reports/report-1', 'Bearer of-ada']]);
    });

    it('is there where dashboards are switched off', async () => {
      isOn.resolves(false);
      expect((await make()).status).to.equal(404);
      expect((await show()).status).to.equal(200);
    });

    it('only for a person in the app, and for an id that is one', async () => {
      expect((await show('report-1', {})).status).to.equal(401);
      const program = await show('report-1', { ...as(PROGRAM), authorization: 'Bearer of-a-program' });
      expect([program.status, program.text.includes('APP_SESSION_REQUIRED')]).to.deep.equal([403, true]);
      expect((await show('a%2Fb')).status).to.equal(400);
      expect(api.asked).to.deep.equal([]);
    });

    it('a closed one says whose it is and since when, one that is not there nothing', async () => {
      api.answer = () => ({ status: 403, body: { detail: "You can't open this report now.", details: { reasonCode: 'report_closed', own: false, sharedBy: 'Ada Maker', sharedAt: 5 } } });
      const closed = refusalOf(await show());
      expect(closed).to.include({ status: 403, reasonCode: 'report_closed' });
      expect(closed.details).to.deep.equal({ own: false, sharedBy: 'Ada Maker', sharedAt: 5 });
      api.answer = () => ({ status: 404, body: { detail: 'Report not found.', details: { reasonCode: 'not_found' } } });
      expect(refusalOf(await show())).to.include({ status: 404, message: 'Report not found.' });
      api.answer = () => ({ status: 409, body: { detail: 'Newer.', details: { reasonCode: 'newer_version' } } });
      expect(refusalOf(await show())).to.include({ status: 409, reasonCode: 'newer_version' });
      api.answer = () => ({ dropped: true });
      expect((await show()).status).to.equal(503);
    });

    it('leaves the names, the words and how long it took out of the log', async () => {
      const records = captureLogRecords();
      const answers = [{ body: report }, { status: 403, body: { detail: WORDS.value, details: { reasonCode: 'report_closed', own: false, sharedBy: 'Ada Maker', sharedAt: 5 } } }];
      for (const answer of answers) {
        api.answer = () => answer;
        const id = newRequestId('dash');
        await show('report-1', { ...signedIn, 'x-request-id': id });
        while (!recordsOf(records, id).some((r) => r.message === 'http.request.end')) await new Promise((r) => setImmediate(r));
        const lines = recordsOf(records, id);
        const said = JSON.stringify(lines, (_k, v: unknown) => (v instanceof Error ? Object.assign({}, v, { message: v.message, stack: v.stack }) : v));
        for (const word of ['Ada Maker', WORDS.title, WORDS.value, 'duration_ms":']) expect(said).to.not.contain(word);
      }
    });
  });

  it('waits longer than the service takes for each', async () => {
    const waited: number[] = [];
    const timeout = AbortSignal.timeout.bind(AbortSignal);
    sinon.stub(AbortSignal, 'timeout').callsFake((ms) => {
      waited.push(ms);
      return timeout(20);
    });
    api.answer = () => new Promise(() => undefined);
    expect([(await make()).status, (await show()).status]).to.deep.equal([504, 504]);
    expect(waited).to.deep.equal([MAKE_WAIT_MS, SHOW_WAIT_MS]);
  });
});
