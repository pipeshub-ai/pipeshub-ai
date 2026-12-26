/**
 * The usage push plug-in: sends what the telemetry plug-in collects to the
 * collector over HTTP (`telemetry.service.ts`), and owns the stored push
 * settings and the install's identity there. It is built only together with
 * the telemetry plug-in, which it reads from; a build without it collects the
 * same data and pushes none of it.
 */
import type { PlatformPlugin } from '../../libs/plugins/types';
import { KeyValueStoreService } from '../../libs/services/keyValueStore.service';
import { loadConfigurationManagerConfig } from '../../modules/configuration_manager/config/config';
import { COLLECTION_NEEDS_CONSENT } from '../../edition';
import { isCollecting, isTelemetryEnabled } from '../telemetry/flag';
import { startTelemetry, TelemetryService } from './telemetry.service';

const telemetryPushPlugin: PlatformPlugin = {
  name: 'telemetry-push',
  register(ctx) {
    // The telemetry plug-in then leaves the stored setting to this one's loop.
    ctx.provideCapability('usage-push', { appliesStoredSetting: true });
    if (!isTelemetryEnabled()) return;

    // Heard after the telemetry plug-in has set the gauge and the consent.
    ctx.onEvent('org.data_collection_setting.changed', (e) => {
      const service = TelemetryService.current();
      if (!COLLECTION_NEEDS_CONSENT) {
        // Ships the opt-out itself: once the setting is stored the push loop stops.
        return e.enabled ? undefined : service?.flush();
      }
      if (!e.enabled && !isCollecting()) service?.discardCollected();
      return undefined;
    });
    ctx.onStart(() => {
      startTelemetry(
        KeyValueStoreService.getInstance(loadConfigurationManagerConfig()),
      );
    });
    ctx.onShutdown(async () => {
      await TelemetryService.current()?.shutdown();
    });
  },
};

export default telemetryPushPlugin;
