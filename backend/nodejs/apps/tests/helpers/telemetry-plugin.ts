import { loadPlugins, resetPlugins } from '../../src/libs/plugins';
import telemetryPlugin from '../../src/plugins/telemetry';
import telemetryPushPlugin from '../../src/plugins/telemetry-push';

/**
 * Call inside a `describe`: loads the telemetry plug-in and its push plug-in for
 * its tests, so what the code under test announces reaches the event buffer, the
 * metrics and the push service as it does in a build with both.
 */
export function useTelemetryPlugin(): void {
  before(async () => {
    resetPlugins();
    await loadPlugins([telemetryPlugin, telemetryPushPlugin]);
  });
  after(() => {
    resetPlugins();
  });
}
