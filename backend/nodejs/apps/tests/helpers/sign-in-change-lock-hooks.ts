/**
 * The lock that orders sign-in changes between server processes is process-wide: `Application.initialize()` installs
 * it once at boot. A test that boots the app leaves it installed, so a later test in the same mocha worker that saves
 * sign-in or mail settings would wait for a database that is not there. Each test starts without it. Loaded by
 * `.mocharc.yaml`.
 */
import { setSignInChangeLock } from '../../src/modules/auth/utils/signInChanges';

export const mochaHooks = {
  beforeEach(): void {
    setSignInChangeLock();
  },
};
