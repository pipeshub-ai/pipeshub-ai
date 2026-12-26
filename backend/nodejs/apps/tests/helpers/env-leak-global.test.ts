import { expect } from 'chai';
import { changedKeys, createEnvLeakHooks, unlistedChanges } from './env-leak-global';

describe('env-leak-global: a test file that leaves process.env changed fails', () => {
  it('names each key set, changed or deleted, never a value', () => {
    const keys = changedKeys({ A: '1', B: 'x', C: 'gone' }, { A: '1', B: 'y', D: 'new-secret' });
    expect(keys).to.deep.equal(['B (changed)', 'C (deleted)', 'D (set)']);
    expect(keys.join(' ')).to.not.contain('new-secret');
  });

  it('fails the file whose end differs from what it found, and the next file starts from there', () => {
    const KEY = 'ENV_LEAK_GLOBAL_PROBE';
    const saved = process.env[KEY];
    const hooks = createEnvLeakHooks();
    const context = { currentTest: { file: __filename } } as never;
    try {
      hooks.beforeAll();
      hooks.beforeEach.call(context);
      process.env[KEY] = 'left behind';
      expect(() => hooks.afterAll()).to.throw(
        /tests\/helpers\/env-leak-global\.test\.ts left process\.env changed: ENV_LEAK_GLOBAL_PROBE \(set\)/,
      );
      hooks.beforeAll();
      hooks.beforeEach.call(context);
      expect(() => hooks.afterAll(), 'reported once, not again by the next file').to.not.throw();
    } finally {
      if (saved === undefined) delete process.env[KEY];
      else process.env[KEY] = saved;
    }
  });

  it('in a serial run, names how many files ran rather than each of them, and says a test-less file blames the next', () => {
    const KEY = 'ENV_LEAK_GLOBAL_PROBE';
    const saved = process.env[KEY];
    const hooks = createEnvLeakHooks();
    try {
      hooks.beforeAll();
      hooks.beforeEach.call({ currentTest: { file: '/x/tests/a.test.ts' } } as never);
      hooks.beforeEach.call({ currentTest: { file: '/x/tests/b.test.ts' } } as never);
      process.env[KEY] = 'left behind';
      let message = '';
      try {
        hooks.afterAll();
      } catch (error) {
        message = (error as Error).message;
      }
      expect(message).to.match(/^one of the 2 files of this run left process\.env changed: ENV_LEAK_GLOBAL_PROBE \(set\)/);
      expect(message).to.not.contain('a.test.ts');
      expect(message).to.contain('no test to run');
    } finally {
      if (saved === undefined) delete process.env[KEY];
      else process.env[KEY] = saved;
    }
  });

  it('passes a file that puts back what it changed', () => {
    const hooks = createEnvLeakHooks();
    hooks.beforeAll();
    hooks.beforeEach.call({ currentTest: { file: __filename } } as never);
    const saved = process.env.HOME;
    process.env.HOME = '/elsewhere';
    process.env.HOME = saved;
    expect(() => hooks.afterAll()).to.not.throw();
  });

  it('lets a listed file keep the keys it is listed with, and no others', () => {
    const leaks = { 'tests/listed.test.ts': { keys: ['LISTED'], reason: 'a test entry' } };
    const after = { LISTED: '1', OTHER: '1' };
    expect(unlistedChanges(['tests/listed.test.ts'], {}, after, leaks)).to.deep.equal(['OTHER (set)']);
    expect(unlistedChanges(['tests/unlisted.test.ts'], {}, after, leaks), "another file's entry does not cover it").to.deep.equal([
      'LISTED (set)',
      'OTHER (set)',
    ]);
  });
});
