import { describe, it, expect, beforeEach } from 'vitest';
import { useConnectorsStore } from '../store';
import { makeInstance } from './fixtures';

const row = makeInstance({ _key: 'c1', status: null });
const store = () => useConnectorsStore.getState();

beforeEach(() => {
  useConnectorsStore.setState({ activeConnectors: [row], instances: [row], removingInstanceIds: [], deletedInstanceIds: [] });
});

describe('an accepted removal survives a stale connector list', () => {
  it('a list read before the removal does not put the old status back', () => {
    store().setInstanceRemoving('c1', true);
    store().setActiveConnectors([row]);
    expect(store().activeConnectors[0].status).toBe('DELETING');
    expect(store().instances[0].status).toBe('DELETING');
  });

  it('a row read before the removal (a sync poll) does not put the old status back', () => {
    store().setInstanceRemoving('c1', true);
    store().upsertConnectorInstance({ ...row, status: 'SYNCING' });
    expect(store().activeConnectors[0].status).toBe('DELETING');
    expect(store().instances[0].status).toBe('DELETING');
  });

  it('once the removal is put back, a list shows the status it has', () => {
    store().setInstanceRemoving('c1', true);
    store().setInstanceRemoving('c1', false, null);
    expect(store().instances[0].status).toBeNull();
    store().setActiveConnectors([row]);
    expect(store().activeConnectors[0].status).toBeNull();
  });

  it('a list without the row keeps it until its own poll sees the removal end', () => {
    store().setInstanceRemoving('c1', true);
    store().setActiveConnectors([], 'team');
    expect(store().activeConnectors.map((c) => [c._key, c.status])).toEqual([['c1', 'DELETING']]);
    store().removeConnectorInstance('c1');
    store().setActiveConnectors([], 'team');
    expect(store().activeConnectors).toEqual([]);
  });

  it('a held row is kept only in its own catalog', () => {
    const personal = makeInstance({ _key: 'personal-1', scope: 'personal', status: null });
    const team = makeInstance({ _key: 'team-1', scope: 'team', status: null });
    useConnectorsStore.setState({ activeConnectors: [personal], instances: [personal] });
    store().setInstanceRemoving('personal-1', true);
    store().setActiveConnectors([team], 'team');
    expect(store().activeConnectors.map((c) => c._key)).toEqual(['team-1']);
    useConnectorsStore.setState({ activeConnectors: [personal] });
    store().setActiveConnectors([], 'personal');
    expect(store().activeConnectors.map((c) => [c._key, c.status])).toEqual([['personal-1', 'DELETING']]);
  });

  it('once the connector is gone it is no longer held', () => {
    store().setInstanceRemoving('c1', true);
    store().removeConnectorInstance('c1');
    expect(store().removingInstanceIds).toEqual([]);
  });
});
