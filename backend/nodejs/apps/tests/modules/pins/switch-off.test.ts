import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { setDashboardRepository } from '../../../src/libs/repositories/dashboard';
import { setItemPinRepository } from '../../../src/libs/repositories/item-pin';
import { getUserRepository } from '../../../src/libs/repositories/user';
import { DASHBOARDS_AVAILABLE } from '../../../src/modules/dashboards/availability';
import { setDashboardsSettingsSource, type DashboardsSettingsSource } from '../../../src/modules/dashboards/feature';
import * as settings from '../../../src/modules/configuration_manager/utils/util';
import { ADA, as, ORG } from '../dashboards/support/fake-dashboards';
import { MemoryPins, PIN_OPERATIONS, PinsHttp } from './support/pins-http';

describe('pins API: switched off with the dashboards', () => {
  let api: PinsHttp;
  let pins: MemoryPins;
  beforeEach(async () => {
    sinon.stub(getUserRepository(), 'getAuthSnapshot').resolves({ role: 'member' } as never);
    setItemPinRepository((pins = new MemoryPins()));
    setDashboardRepository({ findOpenableSummaries: async () => [] } as never);
    await pins.pin({ orgId: ORG, userId: ADA }, { kind: 'artifact', id: 'f1' }, { hidden: [], unread: [] });
    api = new PinsHttp();
  });
  afterEach(async () => {
    await api.stop();
    sinon.restore();
    setItemPinRepository();
    setDashboardRepository();
    setDashboardsSettingsSource();
  });

  /** What each operation answers; `unknown` for the answer of an address that does not exist. */
  const answers = async (): Promise<string[]> => {
    const said = new Set<string>();
    for (const { method, path } of PIN_OPERATIONS('artifact/f1')) {
      const got = await api.call(method, path, as());
      const unknown = { error: { code: 'NOT_FOUND', message: `Cannot ${method} /api/v1/pins${path || '/'}`.replace(/\/$/, '') } };
      const asUnknown = got.status === 404 && JSON.stringify(got.body).replace('/pins/"', '/pins"') === JSON.stringify(unknown) && got.headers['cache-control'] === undefined;
      said.add(asUnknown ? 'unknown' : String(got.status));
    }
    return [...said];
  };

  it('a build without dashboards knows no such address, and keeps what is pinned', async () => {
    await api.start(undefined, DASHBOARDS_AVAILABLE);
    expect(await answers()).to.deep.equal(['unknown']);
    expect(pins.rows).to.have.length(1);
    expect(api.connectors.asked).to.deep.equal([]);
  });

  it('nor does one that has them where the flag is off or cannot be read', async () => {
    const read = settings.getPlatformSettingsFromStore;
    sinon.stub(settings, 'getPlatformSettingsFromStore').callsFake(async (store) =>
      'flag' in store ? ({ featureFlags: { ENABLE_DASHBOARDS: store.flag } } as never) : read(store),
    );
    await api.start();
    const flag = (value: unknown): DashboardsSettingsSource => async () => ({ get: null as never, flag: value }) as never;
    const sources: Record<string, DashboardsSettingsSource> = {
      off: flag(false),
      'a word that is not true': flag('true'),
      'no store yet': async () => null,
      'a store that fails': () => Promise.reject(new Error('store down')),
    };
    for (const [name, source] of Object.entries(sources)) {
      setDashboardsSettingsSource(source);
      expect(await answers(), name).to.deep.equal(['unknown']);
    }
    expect(pins.rows).to.have.length(1);
    setDashboardsSettingsSource(flag(true));
    expect(await answers()).to.not.include('unknown');
  });
});
