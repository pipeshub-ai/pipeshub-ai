import { expect } from 'chai';
import sinon from 'sinon';
import { emitPlatformEvent } from '../../src/libs/platform-events';
import { loadPlugins, resetPlugins } from '../../src/libs/plugins';
import { mochaHooks } from './plugins-unloaded-hooks';

describe('plugins-unloaded-hooks: a test file leaves no plug-in behind for the next one', () => {
  afterEach(() => resetPlugins());

  it('stops the plug-ins a file loaded from hearing events once the file has ended', async () => {
    const heard = sinon.stub();
    resetPlugins();
    await loadPlugins([
      { name: 'left-behind', register: (ctx) => void ctx.onEvent('org.data_collection_setting.changed', heard) },
    ]);
    emitPlatformEvent('org.data_collection_setting.changed', { orgId: 'o', enabled: true });
    expect(heard.callCount, 'while the file runs').to.equal(1);

    mochaHooks.afterAll();

    emitPlatformEvent('org.data_collection_setting.changed', { orgId: 'o', enabled: true });
    expect(heard.callCount, 'after it').to.equal(1);
  });
});
