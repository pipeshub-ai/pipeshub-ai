/**
 * The usage telemetry plug-in: everything this build knows about collecting
 * usage data lives in this directory. The application does not import it; it
 * announces platform events and this plug-in turns them into the metrics and
 * events the collector receives. Pushing them to the collector over HTTP is
 * the push plug-in's (src/plugins/telemetry-push), which a build may leave out.
 */
import { metricsBackend } from './metrics-backend';
import { recordAuthAttempt } from './modules/auth-metrics';
import { Router, type RequestHandler } from 'express';
import type { Container } from 'inversify';
import type { PlatformPlugin, PluginContext } from '../../libs/plugins/types';
import { getCapability } from '../../libs/plugins/capabilities';
import { watchStoredCollectionSetting } from './collection-setting';
import type { McpCaller } from '../../libs/platform-events/events';
import { loadConfigurationManagerConfig } from '../../modules/configuration_manager/config/config';
import { forEnumeratedOrg } from '../../libs/context/orgContext';
import { getUserRepository } from '../../libs/repositories/user';
import { KeyValueStoreService } from '../../libs/services/keyValueStore.service';
import { Logger } from '../../libs/services/logger.service';
import { eventBuffer, recordEvent } from './event-buffer';
import {
  isCollecting,
  isTelemetryEnabled,
  setCollectionConsent,
  TELEMETRY_COLLECTION_FLAG,
} from './flag';
import { COLLECTION_NEEDS_CONSENT } from '../../edition';
import { clientTags, domainFromEmail, normalizeOrgId } from './identity';
import {
  startInstallMetricsRefresh,
  startOrgMetricsRefresh,
} from './metrics.refresh.service';
import { recordServiceActivity } from './modules/activity-metrics';
import { recordClientRequest } from './modules/client-metrics';
import { setMetricCollectionEnabled } from './modules/collection-metrics';
import { dbMetrics } from './modules/db-metrics';
import { docstoreMetrics } from './modules/docstore-metrics';
import { janitorMetrics } from './modules/janitor-metrics';
import { messagingMetrics } from './modules/messaging-metrics';
import { setMongoMissingIndexes } from './modules/mongo-index-metrics';
import { recordRateLimitStoreFallback } from './modules/rate-limit-store-metrics';
import { metricsMiddleware } from './telemetry.middleware';
import { registerDataCollectionApiDocs } from './settings/api-docs';
import {
  DATA_COLLECTION_MOUNT_PATH,
  dataCollectionRouterFactory,
} from './settings/data-collection.routes';

const logger = Logger.getInstance({ service: 'Telemetry' });

/** Event props every MCP event carries, named as the collector expects. */
function mcpProps(caller: McpCaller): Record<string, unknown> {
  return {
    orgId: caller.orgId,
    userId: caller.userId,
    domain: caller.emailDomain,
    auth_type: caller.authType,
    ...(caller.oauthClientId !== undefined
      ? { oauth_client_id: caller.oauthClientId }
      : {}),
    ...clientTags(caller),
  };
}

/**
 * Whether the account joined the org by invitation: anyone but the org's longest-standing account, the one that
 * created it. False when that cannot be read, so a lookup failure never invents an acceptance.
 */
async function joinedByInvitation(
  orgId: string | undefined,
  userId: string | undefined,
): Promise<boolean> {
  if (!orgId || !userId) return false;
  try {
    const creator = await forEnumeratedOrg(orgId, 'account_setup', () =>
      getUserRepository().getOldestId(orgId),
    );
    return creator !== null && creator !== userId;
  } catch {
    return false;
  }
}

function subscribeProductEvents(ctx: PluginContext): void {
  ctx.onEvent('auth.attempted', (e) => {
    recordAuthAttempt(e.method, e.outcome);
  });
  ctx.onEvent('user.signed_in', (e) => {
    recordEvent('login', {
      orgId: e.orgId,
      userId: e.userId,
      email: e.email,
      domain: domainFromEmail(e.email),
      first_login: e.firstSignIn,
      auth_method: e.authMethod,
    });
  });
  ctx.onEvent('user.account_setup.completed', async (e) => {
    recordEvent('signup', {
      orgId: e.orgId,
      userId: e.userId,
      email: e.email,
      domain: domainFromEmail(e.email),
    });
    if (await joinedByInvitation(e.orgId, e.userId)) {
      recordEvent('invite_accepted', { orgId: e.orgId, userId: e.userId });
    }
  });
  ctx.onEvent('user.invited', (e) => {
    recordEvent('invite_sent', { orgId: e.orgId, userId: e.userId });
  });
  ctx.onEvent('user.password_reset.completed', (e) => {
    recordEvent('password_reset', { orgId: e.orgId, userId: e.userId });
  });
  ctx.onEvent('user.deactivated', (e) => {
    recordEvent('user_deactivated', { orgId: e.orgId, userId: e.userId });
  });
  ctx.onEvent('user.removed', (e) => {
    recordEvent('user_removed', { orgId: e.orgId, userId: e.userId });
  });
  ctx.onEvent('org.created', (e) => {
    recordEvent('org_created', {
      orgId: e.orgId,
      userId: e.adminUserId,
      email: e.contactEmail,
      domain: domainFromEmail(e.contactEmail),
      fullName: e.adminFullName,
      contact_opt_out: e.contactOptOut,
      channel: e.signupChannel,
      ...(e.signupReferrerDomain !== undefined
        ? { referrer_domain: e.signupReferrerDomain }
        : {}),
    });
  });
  ctx.onEvent('org.data_collection_setting.changed', (e) => {
    // A push plug-in, if this build has one, listens after this one: it ships
    // the opt-out, or drops what it holds, once the gauge and consent are set.
    if (!COLLECTION_NEEDS_CONSENT) {
      setMetricCollectionEnabled(normalizeOrgId(e.orgId), e.enabled);
      return;
    }
    // Where recording waits for consent, an opt-out sends nothing: recording
    // stops and what was gathered is dropped. An opt-in records one install-wide
    // series, the same one the service writes at start-up.
    setCollectionConsent(e.enabled);
    if (e.enabled) {
      setMetricCollectionEnabled('', true);
    } else if (!isCollecting()) {
      metricsBackend.reset();
      eventBuffer.drain();
    }
  });
  ctx.onEvent('docstore.mongo.missing_indexes.counted', (e) => {
    setMongoMissingIndexes(e.count);
  });
  ctx.onEvent('http.rate_limit.store_fallback', (e) => {
    recordRateLimitStoreFallback(e.limiter);
  });
  ctx.onEvent('http.request.completed', recordClientRequest);
  ctx.onEvent('personal_access_token.created', (e) => {
    recordEvent('pat_created', {
      orgId: e.orgId,
      userId: e.userId,
      domain: e.emailDomain,
      scope_count: e.scopeCount,
      expiry_days: e.expiryDays,
      ...clientTags(e),
    });
    recordServiceActivity('pat_created', {
      org: e.orgId,
      domain: e.emailDomain,
    });
  });
  ctx.onEvent('personal_access_token.revoked', (e) => {
    recordEvent('pat_revoked', {
      orgId: e.orgId,
      userId: e.userId,
      by_admin: e.byAdmin,
    });
  });
  ctx.onEvent('personal_access_token.knowledge_limit.changed', (e) => {
    recordEvent('pat_access_changed', {
      orgId: e.orgId,
      userId: e.userId,
      domain: e.emailDomain,
      limited: e.limited,
      item_count: e.itemCount,
      ...clientTags(e),
    });
  });
  ctx.onEvent('oauth.token.issued', (e) => {
    recordEvent('oauth_token_issued', {
      grant_type: e.grantType,
      client_id: e.clientId,
      ...clientTags(e),
    });
  });
  ctx.onEvent('mcp.client.connected', (e) => {
    recordEvent('mcp_connected', {
      ...mcpProps(e),
      client_name: e.clientName,
      client_version: e.clientVersion,
    });
    recordServiceActivity('mcp_connected', {
      org: e.orgId,
      domain: e.emailDomain,
    });
  });
  ctx.onEvent('mcp.tool.called', (e) => {
    recordEvent('mcp_tool_called', { ...mcpProps(e), tool: e.tool });
    recordServiceActivity('mcp_tool_called', {
      org: e.orgId,
      domain: e.emailDomain,
    });
  });
}

function subscribeStoreEvents(ctx: PluginContext): void {
  ctx.onEvent('db.query.completed', (e) => {
    dbMetrics.query.observe(
      { service: e.service, site: e.site, class: e.access },
      e.durationSeconds,
    );
  });
  ctx.onEvent('db.unit_of_work.completed', (e) => {
    dbMetrics.uow.observe(
      { service: e.service, outcome: e.outcome },
      e.durationSeconds,
    );
  });
  ctx.onEvent('db.unit_of_work.retried', (e) => {
    dbMetrics.retries.inc({ code: e.cause });
  });
  ctx.onEvent('db.unit_of_work.refused', () => {
    dbMetrics.orgContextMissing.inc();
  });
  ctx.onEvent('db.connection.acquired', (e) => {
    dbMetrics.poolWait.observe({}, e.waitSeconds);
  });
  ctx.onEvent('db.connection.session_role_leaked', () => {
    dbMetrics.roleLeak.inc();
  });

  ctx.onEvent('docstore.write.refused', (e) => {
    docstoreMetrics.fenceRefused.inc({ store: e.store, reason: e.reason });
  });
  ctx.onEvent('docstore.fence.checked', (e) => {
    docstoreMetrics.fenceCheck.observe({}, e.durationSeconds);
  });
  ctx.onEvent('docstore.row_policy.violated', () => {
    docstoreMetrics.rlsViolation.inc();
  });
  ctx.onEvent('docstore.transaction.failed', () => {
    docstoreMetrics.failedTransaction.inc();
  });
  ctx.onEvent('docstore.nul_characters.stripped', (e) => {
    docstoreMetrics.nulStripped.inc({ repo: e.repo, field: e.field }, e.count);
  });
  ctx.onEvent('docstore.shadow_read.compared', (e) => {
    docstoreMetrics.shadowReads.inc({ repo: e.repo, result: e.result });
  });
  ctx.onEvent('docstore.ttl.swept', (e) => {
    docstoreMetrics.ttlSwept.inc({ target: e.target }, e.removed);
  });
  ctx.onEvent('docstore.ttl.sweep_failed', (e) => {
    docstoreMetrics.ttlSweepFailed.inc({ target: e.target });
  });
  ctx.onEvent('janitor.task.ran', (e) => {
    janitorMetrics.run(e.task, e.outcome);
  });
  ctx.onEvent('janitor.items.processed', (e) => {
    janitorMetrics.items(e.task, e.result, e.count, e.dryRun);
  });
  ctx.onEvent('janitor.batch.finished', (e) => {
    janitorMetrics.batch(e.task, e.durationSeconds);
  });
  ctx.onEvent('janitor.backlog.measured', (e) => {
    janitorMetrics.backlog(e.task, e.pending);
  });

  ctx.onEvent('consumer.inbox.failed', (e) => {
    messagingMetrics.inboxErrors.inc({ op: e.operation });
  });
  ctx.onEvent('consumer.delivery.skipped', (e) => {
    messagingMetrics.inboxSkipped.inc({ consumer: e.consumer });
  });
  ctx.onEvent('notification.event.refused', (e) => {
    messagingMetrics.notificationEventRefused.inc({ reason: e.reason });
  });
  ctx.onEvent('notification.event.legacy_signed', () => {
    messagingMetrics.notificationLegacySigned.inc();
  });
}

/**
 * Mounts the router now and fills it in a route hook (at start, once the
 * application has built the configuration manager's container). The API
 * reference is assembled before the start hooks run, so its part is registered
 * here.
 */
function serveDataCollectionSettings(ctx: PluginContext): void {
  const router = Router();
  ctx.useRouter(DATA_COLLECTION_MOUNT_PATH, router);
  registerDataCollectionApiDocs();
  ctx.onRoutes(async () => {
    // Imported at start: the plug-in list is loaded before the application's own modules.
    const { ConfigurationManagerContainer } =
      await import('../../modules/configuration_manager/container/cm_container');
    let container: Container;
    try {
      container = ConfigurationManagerContainer.getInstance();
    } catch {
      // Without them the router stays empty and the application's own routes answer.
      logger.warn(
        'Data Collection settings are not served: the configuration services they need are missing',
      );
      return;
    }
    router.use(dataCollectionRouterFactory()(container));
  });
}

const telemetryPlugin: PlatformPlugin = {
  name: 'telemetry',
  register(ctx) {
    const active = isTelemetryEnabled();
    ctx.provideCapability('data-collection', {
      isActive: () => active,
      isCollecting,
    });
    // The operational registry (agent harness, control plane), whatever the collection flag says, as before: its
    // backend is the one the flag picks.
    ctx.provideCapability('metrics', metricsBackend);
    // The Data Collection settings routes, whatever the collection flag says: an
    // admin can still read and switch off the stored setting.
    serveDataCollectionSettings(ctx);
    if (!active) {
      logger.info(
        `Telemetry disabled (${TELEMETRY_COLLECTION_FLAG} is not 'true')`,
      );
      return;
    }

    ctx.useHttpMiddleware(metricsMiddleware() as RequestHandler);
    subscribeProductEvents(ctx);
    subscribeStoreEvents(ctx);

    const refreshTimers: NodeJS.Timeout[] = [];
    ctx.onStart(() => {
      const kv = KeyValueStoreService.getInstance(
        loadConfigurationManagerConfig(),
      );
      // A push plug-in applies the stored setting in its own loop.
      if (!getCapability('usage-push'))
        refreshTimers.push(watchStoredCollectionSetting(kv, logger));
      refreshTimers.push(
        startOrgMetricsRefresh(logger),
        startInstallMetricsRefresh(kv, logger),
      );
    });
    ctx.onShutdown(() => {
      for (const timer of refreshTimers.splice(0)) clearInterval(timer);
    });
  },
};

export default telemetryPlugin;
