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
    expect(unlistedChanges(['tests/nowhere.test.ts'], {}, { X: '1' })).to.deep.equal(['X (set)']);
  });
});
