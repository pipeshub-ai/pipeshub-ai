/**
 * Loaded via .mocharc.yaml `require` BEFORE any test file.
 *
 * With telemetry off (TELEMETRY_COLLECTION_FLAG false, or an edition default of
 * off) the metrics backend is a no-op chosen at import time. The suite exercises
 * the real prom-client backend, so the flag is set before any src module loads.
 * Tests for the disabled path stub `isTelemetryEnabled` or set the env per test.
 * Recording may also wait for the admin's consent, which the suite gives the same way.
 */
import { existsSync } from 'fs';
import { join } from 'path';

if (process.env.TELEMETRY_COLLECTION_FLAG == null) {
  process.env.TELEMETRY_COLLECTION_FLAG = 'true';
}

// A build without the usage telemetry plug-in has no consent to give.
const flagModule = join(__dirname, '../../src/plugins/telemetry/flag');
if (existsSync(`${flagModule}.ts`) || existsSync(`${flagModule}.js`)) {
  // eslint-disable-next-line @typescript-eslint/no-require-imports
  (require(flagModule) as typeof import('../../src/plugins/telemetry/flag')).setCollectionConsent(true);
}
