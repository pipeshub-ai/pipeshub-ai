import { expect } from 'chai';
import Mocha from 'mocha';
import sinon from 'sinon';
import { emitPlatformEvent } from '../../src/libs/platform-events';
import { loadPlugins, resetPlugins } from '../../src/libs/plugins';
import { mochaGlobalSetup, mochaHooks } from './plugins-unloaded-hooks';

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

  it('unloads them in a serial run whose filter leaves out the last suite of the file', async () => {
    const heard = sinon.stub();
    const heardBy: Record<string, number> = {};
    const root = new Mocha.Suite('', undefined as unknown as Mocha.Context, true);
    const suite = (title: string, file: string, fn: Mocha.AsyncFunc): void => {
      const s = Mocha.Suite.create(root, title);
      s.file = file;
      s.addTest(new Mocha.Test('runs', fn));
    };
    const emit = async (by: string): Promise<void> => {
      heard.resetHistory();
      emitPlatformEvent('org.data_collection_setting.changed', { orgId: 'o', enabled: true });
      heardBy[by] = heard.callCount;
    };
    suite('kept: loads', 'a.test.ts', () =>
      loadPlugins([
        { name: 'left-behind', register: (ctx) => void ctx.onEvent('org.data_collection_setting.changed', heard) },
      ]) as Promise<never>,
    );
    suite('kept: same file', 'a.test.ts', () => emit('a') as Promise<never>);
    suite('left out', 'a.test.ts', () => emit('left out') as Promise<never>);
    suite('kept: next file', 'b.test.ts', () => emit('b') as Promise<never>);

    resetPlugins();
    const runner = new Mocha.Runner(root, { delay: false });
    runner.grep(/kept/, false);
    mochaGlobalSetup.call(runner as Mocha.Runner & { isParallelMode(): boolean });
    const failures = await new Promise<number>((done) => runner.run(done));

    expect(failures).to.equal(0);
    expect(heardBy).to.deep.equal({ a: 1, b: 0 });
  });
});
