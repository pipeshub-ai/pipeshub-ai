import 'reflect-metadata';
import { expect } from 'chai';
import jwt from 'jsonwebtoken';
import sinon from 'sinon';
import { DefaultMcpScopes, OAuthScopes } from '../../../src/modules/oauth_provider/config/scopes.config';
import * as settings from '../../../src/modules/configuration_manager/utils/util';
import { DASHBOARDS_AVAILABLE } from '../../../src/modules/dashboards/availability';
import { setDashboardsSettingsSource, type DashboardsSettingsSource } from '../../../src/modules/dashboards/feature';
import { setDashboardRepository } from '../../../src/libs/repositories/dashboard';
import { getUserRepository } from '../../../src/libs/repositories/user';
import { DashboardsHttp, OPERATIONS } from './support/dashboards-http';
import { ADA, as, DASHBOARD, oneDashboard, ORG, twoTiles } from './support/fake-dashboards';

const OTHER = '64f0c0ffee0000000000000f';
const token = (orgId: string): Record<string, string> => ({ authorization: `Bearer ${jwt.sign({ orgId, userId: ADA }, 'any')}` });
const read = settings.getPlatformSettingsFromStore;
/** A store whose settings, once decrypted, hold this flag. */
const flags = (value: unknown): { get: never; flag: unknown } => ({ get: null as never, flag: value });

describe('dashboards API: switched off', () => {
  let api: DashboardsHttp;
  beforeEach(() => {
    sinon.stub(getUserRepository(), 'getAuthSnapshot').resolves({ role: 'member' } as never);
    sinon.stub(settings, 'getPlatformSettingsFromStore').callsFake(async (store) =>
      'flag' in store ? ({ featureFlags: { ENABLE_DASHBOARDS: store.flag } } as never) : read(store),
    );
    setDashboardRepository(oneDashboard());
    api = new DashboardsHttp();
  });
  afterEach(async () => {
    await api.stop();
    sinon.restore();
    setDashboardRepository();
    setDashboardsSettingsSource();
  });

  /** The status of every operation; `unknown` when the answer is the one of an address that does not exist. */
  const answers = async (headers: Record<string, string>): Promise<Set<string>> => {
    const said = new Set<string>();
    const unknown = await api.call('POST', '-nothing/here', headers, {});
    for (const { method, path, body } of OPERATIONS(DASHBOARD, twoTiles())) {
      const got = await api.call(method, path, headers, body);
      const where = `/api/v1/dashboards${path.split('?')[0]!}`;
      const asUnknown = got.status === unknown.status && got.text === unknown.text.replace('POST', method).replace('/api/v1/dashboards-nothing/here', where);
      const names = (h: object): string => Object.keys(h).filter((n) => n !== 'x-request-id').sort().join();
      said.add(asUnknown && names(got.headers) === names(unknown.headers) ? 'unknown' : String(got.status));
    }
    return said;
  };

  it('this build serves none', () => {
    expect(DASHBOARDS_AVAILABLE).to.equal(false);
  });

  it('a build without them answers as for an address that does not exist, whatever the flag says', async () => {
    const source = sinon.stub<Parameters<DashboardsSettingsSource>, ReturnType<DashboardsSettingsSource>>().resolves(flags(true));
    setDashboardsSettingsSource(source);
    await api.start(undefined, DASHBOARDS_AVAILABLE);
    for (const headers of [{ ...as(), ...token(ORG) }, {}]) expect([...(await answers(headers))]).to.deep.equal(['unknown']);
    expect(source.called, 'the flag is not even read').to.equal(false);
    expect(api.asked).to.deep.equal([]);
  });

  it('so does one that has them where the flag is off, was never set or cannot be read, signed in or not', async () => {
    await api.start();
    const sources: Record<string, DashboardsSettingsSource> = {
      off: async () => flags(false),
      'a word that is not true': async () => flags('true'),
      'never set': async () => ({ get: async () => null }),
      'not JSON': async () => ({ get: async () => '{' as never }),
      'on, but not readable with this key': async () => ({ get: async () => 'not:our:secret' as never }),
      'no store yet': async () => null,
      'a store that fails': async () => ({ get: () => Promise.reject(new Error('store down')) }),
      'no source': () => Promise.reject(new Error('store down')),
    };
    for (const [name, source] of Object.entries(sources)) {
      setDashboardsSettingsSource(source);
      for (const headers of [{ ...as(), ...token(ORG) }, {}]) expect([...(await answers(headers))], name).to.deep.equal(['unknown']);
    }
    expect(api.asked).to.deep.equal([]);
  });

  it('the flag of the organisation the token names decides, and a request that names none is asked to sign in only where that flag is on', async () => {
    const asked: Array<string | null> = [];
    setDashboardsSettingsSource(async (orgId) => {
      asked.push(orgId);
      return flags(orgId === ORG);
    });
    await api.start();
    expect([...(await answers({ ...as(), ...token(ORG) }))]).to.not.include('unknown');
    expect([...(await answers({ ...as({ orgId: OTHER }), ...token(OTHER) }))]).to.deep.equal(['unknown']);
    expect([...(await answers({}))]).to.deep.equal(['unknown']);
    expect(new Set(asked)).to.deep.equal(new Set([ORG, OTHER, null]));
    setDashboardsSettingsSource(async () => flags(true));
    expect([...(await answers({}))]).to.deep.equal(['401']);
  });

  it('no token is offered the scope of a route that nobody serves', () => {
    expect(Object.keys(OAuthScopes).filter((s) => s.startsWith('dashboard'))).to.deep.equal([]);
    expect(DefaultMcpScopes.filter((s) => s.startsWith('dashboard'))).to.deep.equal([]);
  });
});
