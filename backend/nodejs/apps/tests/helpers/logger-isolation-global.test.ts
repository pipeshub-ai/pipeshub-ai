/**
 * The logger-isolation root hook puts back the first logger root after a test that replaced it. Modules loaded before
 * that test (the error middleware among them) keep their named loggers on the first root, so a replaced root left in
 * place would decide nothing for them: a later test that sets the level on `Logger.getInstance()` would leave their
 * lines filtered at the level the first root was left at.
 */
import { expect } from 'chai';
import { Logger } from '../../src/libs/services/logger.service';
import { ErrorMiddleware } from '../../src/libs/middlewares/error.middleware';
import { mochaHooks } from './logger-isolation-global';

describe('logger-isolation hook: a replaced logger root', () => {
  const ctx = {
    currentTest: { fullTitle: () => 'replacing test' },
  } as unknown as Mocha.Context;
  let first: Logger;

  it('puts the first root back after the test that replaced it', () => {
    first = Logger.getInstance();
    (Logger as unknown as { instance: Logger | null }).instance = null;
    expect(Logger.getInstance()).to.not.equal(first);

    mochaHooks.afterEach.call(ctx);

    expect(Logger.getInstance()).to.equal(first);
  });

  it("so the level a test sets on getInstance() is the error middleware's level too", () => {
    (Logger as unknown as { instance: Logger | null }).instance = null;
    Logger.getInstance();
    mochaHooks.afterEach.call(ctx);

    const root = (
      Logger.getInstance() as unknown as { logger: { level: string } }
    ).logger;
    const middleware = (
      ErrorMiddleware as unknown as { logger: { logger: { level: string } } }
    ).logger.logger;
    const saved = root.level;
    try {
      root.level = 'debug';
      expect(middleware.level).to.equal('debug');
    } finally {
      root.level = saved;
    }
  });
});
