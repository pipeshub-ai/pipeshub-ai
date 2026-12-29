'use client';

import { useEffect, useRef } from 'react';
import { useRouter } from 'next/navigation';
import { useTranslation } from 'react-i18next';
import { Flex, Text, Heading } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { LottieLoader } from '@/app/components/ui/lottie-loader';
import {
  useServicesHealthStore,
  selectBackgroundCheckFailed,
  selectApiServerReachable,
  selectAppServices,
  selectInfraServices,
  selectInfraServiceNames,
  APP_SERVICE_LABELS,
  type AppServices,
  type InfraServices,
} from '@/lib/store/services-health-store';
import { toast } from '@/lib/store/toast-store';
import { useUserStore, selectIsAdmin } from '@/lib/store/user-store';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { useShouldPollServiceHealth, logoutAndRedirect, logoutFromWorkspaceMenu } from '@/config';
import { isElectron } from '@/lib/electron';

const CRITICAL_APP_SERVICES = new Set(['query', 'connector']);
const NON_CRITICAL_TOAST_INTERVAL = 60 * 60 * 1000; // 1 hour
const SERVER_RETRY_INTERVAL = 10000; // 10 seconds

function classifyUnhealthyServices(
  appServices: AppServices | null,
  infraServices: InfraServices | null,
  infraServiceNames: Record<string, string> | null,
): { critical: string[]; nonCritical: string[] } {
  const critical: string[] = [];
  const nonCritical: string[] = [];

  if (appServices) {
    for (const [key, status] of Object.entries(appServices)) {
      if (status !== 'unhealthy') continue;
      const label = APP_SERVICE_LABELS[key] || key;
      if (CRITICAL_APP_SERVICES.has(key)) {
        critical.push(label);
      } else {
        nonCritical.push(label);
      }
    }
  }

  if (infraServices) {
    for (const [key, status] of Object.entries(infraServices)) {
      if (status === 'unhealthy') {
        critical.push(infraServiceNames?.[key] || key);
      }
    }
  }

  return { critical, nonCritical };
}

/**
 * The app shell (and its workspace menu) is hidden behind this screen, so it
 * must carry its own way out: a dead desktop server URL would otherwise trap
 * the user here with no logout and no way to point at another server.
 */
function leaveUnreachableServer(): void {
  // The flag is global; left false, the next HealthGate mount (after signing in
  // to another server) would block until the first retry succeeds.
  useServicesHealthStore.setState({ apiServerReachable: true });
  if (isElectron()) {
    logoutFromWorkspaceMenu();
  } else {
    logoutAndRedirect();
  }
}

function BackendUnavailableScreen() {
  const { t } = useTranslation();
  const electron = isElectron();

  return (
    <Flex
      align="center"
      justify="center"
      className="viewport-height"
      style={{
        width: '100%',
        backgroundColor: 'var(--surface-subtle)',
      }}
    >
      <Flex
        direction="column"
        align="center"
        gap="4"
        style={{ maxWidth: 420, textAlign: 'center', padding: '0 24px' }}
      >
        <Flex
          align="center"
          justify="center"
          style={{
            width: 64,
            height: 64,
            borderRadius: 'var(--radius-3)',
            backgroundColor: 'var(--amber-a3)',
          }}
        >
          <MaterialIcon name="cloud_off" size={32} color="var(--amber-11)" />
        </Flex>

        <Heading size="5" style={{ color: 'var(--text-primary)' }}>
          {t('healthGate.title')}
        </Heading>

        <Text size="2" style={{ color: 'var(--text-secondary)', lineHeight: 1.6 }}>
          {t('healthGate.description')}
        </Text>

        <Text size="2" style={{ color: 'var(--text-secondary)', lineHeight: 1.6 }}>
          {t('healthGate.contactAdmin')}
        </Text>

        <LottieLoader variant="loader" size={48} />

        <Button
          intent="accent"
          type="button"
          onClick={leaveUnreachableServer}
        >
          {electron ? t('electron.serverUrlSetup.changeServer') : t('workspaceMenu.logOut')}
        </Button>
      </Flex>
    </Flex>
  );
}

/** How old the feature flags may be before a return to the tab reads them again. */
const FEATURE_FLAGS_MAX_AGE_MS = 60_000;

/**
 * Non-blocking health monitor for the authenticated app, with a blocking
 * gate when the API server itself is unreachable.
 *
 * When the Node.js backend is completely down (all health endpoints fail),
 * a full-page "Waiting for Server" screen is shown and a fast retry loop
 * (every 10 s) attempts to reconnect.  Once the server responds, children
 * are rendered and normal background polling (every 10 min) resumes.
 *
 * When the server IS reachable but some services are unhealthy, persistent
 * or auto-dismissing toasts are shown while children render normally.
 * Individual pages use `<ServiceGate>` to block when the specific services
 * they need are down.
 */
export function HealthGate({ children }: { children: React.ReactNode }) {
  const router = useRouter();
  const { t, i18n } = useTranslation();
  const isAdmin = useUserStore(selectIsAdmin);
  const shouldPoll = useShouldPollServiceHealth();

  const startBackgroundPolling = useServicesHealthStore((s) => s.startBackgroundPolling);
  const stopBackgroundPolling = useServicesHealthStore((s) => s.stopBackgroundPolling);
  const retryServerConnection = useServicesHealthStore((s) => s.retryServerConnection);
  const fetchFeatureFlags = useFeatureFlagsStore((s) => s.fetchFlags);
  const apiServerReachable = useServicesHealthStore(selectApiServerReachable);
  const backgroundCheckFailed = useServicesHealthStore(selectBackgroundCheckFailed);
  const appServices = useServicesHealthStore(selectAppServices);
  const infraServices = useServicesHealthStore(selectInfraServices);
  const infraServiceNames = useServicesHealthStore(selectInfraServiceNames);

  const criticalToastIdRef = useRef<string | null>(null);
  const lastNonCriticalToastRef = useRef<number>(0);
  const retryTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const wasUnreachableRef = useRef(false);

  useEffect(() => {
    fetchFeatureFlags();
  }, [fetchFeatureFlags]);

  // An admin may turn a Labs feature on or off while this tab is open. Coming back to the tab reads
  // the flags again, at most once a minute, so what the page offers follows the switch without a reload.
  useEffect(() => {
    if (typeof document === 'undefined') return;
    const refresh = () => {
      if (document.visibilityState !== 'visible') return;
      void useFeatureFlagsStore.getState().refreshIfStale(FEATURE_FLAGS_MAX_AGE_MS);
    };
    document.addEventListener('visibilitychange', refresh);
    window.addEventListener('focus', refresh);
    return () => {
      document.removeEventListener('visibilitychange', refresh);
      window.removeEventListener('focus', refresh);
    };
  }, []);

  // ── Background polling, only while this user is allowed to watch health ──
  useEffect(() => {
    if (!shouldPoll) return;
    startBackgroundPolling();
    return () => {
      stopBackgroundPolling();
      if (criticalToastIdRef.current) {
        toast.dismiss(criticalToastIdRef.current);
        criticalToastIdRef.current = null;
      }
    };
  }, [shouldPoll, startBackgroundPolling, stopBackgroundPolling]);

  // ── Refresh data on server recovery to clear stale state ────────────────
  useEffect(() => {
    if (!apiServerReachable) {
      wasUnreachableRef.current = true;
      return;
    }
    if (wasUnreachableRef.current) {
      wasUnreachableRef.current = false;
      router.refresh();
      void fetchFeatureFlags();
    }
  }, [apiServerReachable, router, fetchFeatureFlags]);

  // ── Fast retry when server is unreachable ────────────────────────────────
  useEffect(() => {
    if (apiServerReachable) {
      if (retryTimerRef.current) {
        clearTimeout(retryTimerRef.current);
        retryTimerRef.current = null;
      }
      return;
    }

    // A retry that succeeds re-renders and cleans this effect up while it is still awaited:
    // without the flag it would schedule one more timer that nothing ever clears.
    let active = true;
    const scheduleRetry = () => {
      retryTimerRef.current = setTimeout(async () => {
        await retryServerConnection();
        if (active) scheduleRetry();
      }, SERVER_RETRY_INTERVAL);
    };
    scheduleRetry();

    return () => {
      active = false;
      if (retryTimerRef.current) {
        clearTimeout(retryTimerRef.current);
        retryTimerRef.current = null;
      }
    };
  }, [apiServerReachable, retryServerConnection]);

  // ── Show / update / dismiss toasts based on health status ────────────────
  useEffect(() => {
    if (!apiServerReachable) {
      if (criticalToastIdRef.current) {
        toast.dismiss(criticalToastIdRef.current);
        criticalToastIdRef.current = null;
      }
      return;
    }

    if (!backgroundCheckFailed) {
      if (criticalToastIdRef.current) {
        toast.dismiss(criticalToastIdRef.current);
        criticalToastIdRef.current = null;
      }
      return;
    }

    const { critical, nonCritical } = classifyUnhealthyServices(
      appServices,
      infraServices,
      infraServiceNames,
    );

    // Critical services → persistent toast
    if (critical.length > 0) {
      // Service names are only useful to someone who can act on them, and the
      // status page is admin-only. Unknown (profile still loading) counts as a
      // member.
      const description =
        isAdmin === true
          ? t('healthGate.toasts.affected', { services: critical.join(', ') })
          : t('healthGate.toasts.featuresUnavailableReconnect');
      // The profile often resolves after the first failed health check, so the
      // action is set on every pass: an admin who was still "unknown" when the
      // toast appeared would otherwise never get the button.
      const adminAction =
        isAdmin === true
          ? {
              label: t('healthGate.toasts.viewStatus'),
              onClick: () => router.push('/workspace/services'),
            }
          : undefined;
      if (criticalToastIdRef.current === null) {
        criticalToastIdRef.current = toast.error(
          t('healthGate.toasts.servicesUnavailableTitle'),
          {
            description,
            duration: null,
            ...(adminAction && { action: adminAction }),
          },
        );
      } else {
        toast.update(criticalToastIdRef.current, {
          title: t('healthGate.toasts.servicesUnavailableTitle'),
          description,
          action: adminAction,
        });
      }
    } else if (criticalToastIdRef.current !== null) {
      toast.dismiss(criticalToastIdRef.current);
      criticalToastIdRef.current = null;
    }

    // Non-critical services (indexing, docling) → auto-dismiss toast, once per hour
    if (nonCritical.length > 0) {
      const now = Date.now();
      if (now - lastNonCriticalToastRef.current >= NON_CRITICAL_TOAST_INTERVAL) {
        lastNonCriticalToastRef.current = now;
        toast.warning(
          isAdmin === true
            ? t('healthGate.toasts.servicesDown', {
                count: nonCritical.length,
                services: new Intl.ListFormat(i18n.language, { type: 'conjunction' }).format(nonCritical),
              })
            : t('healthGate.toasts.featuresUnavailable'),
          {
            ...(isAdmin === true && {
              action: {
                label: t('healthGate.toasts.viewStatus'),
                onClick: () => router.push('/workspace/services'),
              },
            }),
          },
        );
      }
    }
  }, [apiServerReachable, backgroundCheckFailed, appServices, infraServices, infraServiceNames, isAdmin, router, t, i18n.language]);

  if (!apiServerReachable) {
    return <BackendUnavailableScreen />;
  }

  return <>{children}</>;
}
