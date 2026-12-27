/**
 * Every session check asks whether the session's organisation is live (`libs/utils/org-liveness.ts`). A unit test has
 * no database, so each test starts with every organisation live and nothing remembered; a test about deleted
 * organisations installs its own reader with `setOrgLivenessReader`. Loaded by `.mocharc.yaml`.
 */
import { setOrgLivenessReader } from '../../src/libs/utils/org-liveness';

export const mochaHooks = {
  beforeEach(): void {
    setOrgLivenessReader(async () => true);
  },
};
