import type { ErrorRequestHandler, RequestHandler, Router } from 'express';
import { servesNoRoute, servingRouter } from '../../libs/http/serving-router';
import { KeyValueStoreService } from '../../libs/services/keyValueStore.service';
import { Logger } from '../../libs/services/logger.service';
import { claimedOrgId } from '../agent-harness/transport/harness-switch';
import { loadConfigurationManagerConfig } from '../configuration_manager/config/config';
import { getPlatformSettingsFromStore } from '../configuration_manager/utils/util';
import { DASHBOARDS_AVAILABLE } from './availability';

const logger = Logger.getInstance({ service: 'DashboardsFeature' });

/**
 * The settings an organisation's flag is read from; null while they cannot be read. One document serves the whole install
 * here, whoever asks. A build that keeps settings per organisation supplies its own at boot, and gives null for a request that
 * names none.
 */
export type DashboardsSettingsSource = (
  orgId: string | null,
) => Promise<Pick<KeyValueStoreService, 'get'> | null>;

const installSettings: DashboardsSettingsSource = () => {
  const store = KeyValueStoreService.getInstance(
    loadConfigurationManagerConfig(),
  );
  return Promise.resolve(store.isConnected() ? store : null);
};

let settingsOf: DashboardsSettingsSource = installSettings;

/** Replaces where the flag is read from; no argument restores the default. */
export function setDashboardsSettingsSource(
  source: DashboardsSettingsSource = installSettings,
): void {
  settingsOf = source;
}

export const DashboardsFeature = {
  /** The ENABLE_DASHBOARDS flag. Off unless it can be read as on. */
  async isOn(orgId: string | null): Promise<boolean> {
    try {
      const store = await settingsOf(orgId);
      if (!store) return false;
      const { featureFlags } = await getPlatformSettingsFromStore(store);
      return featureFlags.ENABLE_DASHBOARDS === true;
    } catch (error) {
      logger.warn('Could not read the dashboards flag; leaving it off', {
        error_type: error instanceof Error ? error.name : typeof error,
      });
      return false;
    }
  },
};

/**
 * Serves the router where this build has dashboards and the organisation's flag is on. Anywhere else its addresses do not
 * exist: the request goes on to whatever answers an unknown one. The organisation is the one the token claims, unverified,
 * and decides nothing else: each route authenticates the same token itself.
 */
export const whenDashboardsAreOn = (
  router: Router,
  available: boolean = DASHBOARDS_AVAILABLE,
): RequestHandler & { routes: Router } =>
  servingRouter((req, res, next) => {
    if (!available) {
      next();
      return;
    }
    DashboardsFeature.isOn(claimedOrgId(req)).then((on) => {
      if (on) void router(req, res, next);
      else next();
    }, next);
  }, router);

/**
 * For straight after the app's body parsers: a body they cannot read is refused before the router, and where dashboards are served
 * that answer is no more to be kept than the router's own. Anywhere else it stays as for an unknown address.
 */
export const noStoreForRefusedBodies = (
  available: boolean = DASHBOARDS_AVAILABLE,
): ErrorRequestHandler =>
  servesNoRoute<ErrorRequestHandler>(function noStoreForRefusedBody(
    error,
    req,
    res,
    next,
  ) {
    if (!available) {
      next(error);
      return;
    }
    void DashboardsFeature.isOn(claimedOrgId(req)).then((on) => {
      if (on) res.setHeader('Cache-Control', 'no-store');
      next(error);
    });
  }, 'sets Cache-Control: no-store on the refusal of a body and passes it on');
