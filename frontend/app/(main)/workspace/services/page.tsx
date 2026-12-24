'use client';

import { ServicesSkeleton } from '@/app/(main)/workspace/components/settings-skeletons';
import React, { useEffect, useCallback, useState, useMemo, useRef } from 'react';
import { useRouter } from 'next/navigation';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import {
  Box,
  Flex,
  Text,
  Heading,
  Badge,
  Button,
} from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useToastStore } from '@/lib/store/toast-store';
import { useUserStore, selectIsAdmin, selectIsProfileInitialized } from '@/lib/store/user-store';
import {
  useServicesHealthStore,
  selectInfraServices,
  selectAppServices,
  selectLastChecked,
  type ServiceStatus,
  type AppServices,
} from '@/lib/store/services-health-store';
import { apiClient, toastApiFailure } from '@/lib/api';
import { HealthWarnings, readHealthWarnings } from './health-warnings';
import { VectorDbMemoryWarning } from './vector-db-memory';
import { getVectorDbMemoryReport, type VectorDbMemoryReport } from './api';
import { AgentHarnessHealthRow, agentHarnessHealthOf, type AgentHarnessHealth } from './agent-harness-health';
import { serviceRowExtras } from '@/config';
import { ServiceReason } from './service-reason';
import { buildInfraServices, type Deployment, type ServiceMeta } from './infra-services';
import { SettingsPageContainer } from '@/app/(main)/workspace/components/settings-page-container';
import { appLocale } from '@/lib/utils/app-locale';

// ========================================
// Service metadata
// ========================================

const LOGO_SIZE = 22;

function buildAppServices(
  t: TFunction,
  appServices: AppServices | null,
  reasons: Record<string, string>,
): ServiceMeta[] {
  const services: ServiceMeta[] = [
    { key: 'query', icon: 'search', label: t('workspace.services.app.query.label'), description: t('workspace.services.app.query.description') },
    { key: 'connector', icon: 'hub', label: t('workspace.services.app.connector.label'), description: t('workspace.services.app.connector.description') },
    { key: 'indexing', icon: 'dataset', label: t('workspace.services.app.indexing.label'), description: t('workspace.services.app.indexing.description') },
    { key: 'docling', icon: 'description', label: t('workspace.services.app.docling.label'), description: t('workspace.services.app.docling.description') },
  ];

  // Parsing + extraction are opt-in (USE_PARSING_SERVICE); the health API only reports them when enabled
  if (appServices && 'parsing' in appServices) {
    services.push({ key: 'parsing', icon: 'article', label: t('workspace.services.app.parsing.label'), description: t('workspace.services.app.parsing.description') });
  }
  if (appServices && 'extraction' in appServices) {
    services.push({ key: 'extraction', icon: 'data_object', label: t('workspace.services.app.extraction.label'), description: t('workspace.services.app.extraction.description') });
  }
  for (const extra of serviceRowExtras) {
    const row = extra(t, appServices, reasons);
    if (row) services.push(row);
  }

  return services;
}

// ========================================
// Sub-components
// ========================================

function ServiceStatusBadge({ status }: { status: ServiceStatus | undefined }) {
  const { t } = useTranslation();
  if (!status || status === 'unknown') {
    return (
      <Badge color="gray" variant="soft" size="1" style={{ flexShrink: 0 }}>
        {t('workspace.services.statusUnknown')}
      </Badge>
    );
  }
  if (status === 'healthy') {
    return (
      <Badge color="green" variant="soft" size="1" style={{ flexShrink: 0 }}>
        {t('workspace.services.statusHealthy')}
      </Badge>
    );
  }
  return (
    <Badge color="red" variant="soft" size="1" style={{ flexShrink: 0 }}>
      {t('workspace.services.statusUnhealthy')}
    </Badge>
  );
}

function ServiceRow({
  meta,
  status,
  displayName,
}: {
  meta: ServiceMeta;
  status: ServiceStatus | undefined;
  displayName?: string;
}) {
  return (
    <Flex
      align={meta.reason ? 'start' : 'center'}
      gap="3"
      style={{
        padding: '12px 14px',
        border: '1px solid var(--slate-4)',
        borderRadius: 'var(--radius-2)',
        backgroundColor: 'var(--slate-1)',
      }}
    >
      {/* Icon box */}
      <Flex
        align="center"
        justify="center"
        style={{
          width: 36,
          height: 36,
          borderRadius: 'var(--radius-2)',
          backgroundColor: 'var(--slate-3)',
          flexShrink: 0,
        }}
      >
        {meta.logoSlug ? (
          <Box
            role="img"
            aria-label={`${meta.label} logo`}
            style={{
              width: LOGO_SIZE,
              height: LOGO_SIZE,
              backgroundImage: `url(/icons/logos/${meta.logoSlug}.svg)`,
              backgroundRepeat: 'no-repeat',
              backgroundPosition: 'center',
              backgroundSize: 'contain',
            }}
          />
        ) : meta.icon ? (
          <MaterialIcon name={meta.icon} size={18} color="var(--slate-11)" />
        ) : null}
      </Flex>

      {/* Label + description */}
      <Box style={{ flex: 1, minWidth: 0 }}>
        <Text size="2" weight="medium" style={{ color: 'var(--slate-12)', display: 'block' }}>
          {displayName || meta.label}
        </Text>
        <Text
          size="1"
          style={{
            color: 'var(--slate-11)',
            display: 'block',
            marginTop: 2,
            fontWeight: 300,
            overflow: 'hidden',
            textOverflow: 'ellipsis',
            whiteSpace: 'nowrap',
          }}
        >
          {meta.description}
        </Text>
        <ServiceReason text={meta.reason} />
      </Box>

      {/* Status badge */}
      <ServiceStatusBadge status={status} />
    </Flex>
  );
}

// ========================================
// Page
// ========================================

export default function ServicesPage() {
  const { t } = useTranslation();
  const router = useRouter();
  const isAdmin = useUserStore(selectIsAdmin);
  const isProfileInitialized = useUserStore(selectIsProfileInitialized);

  const addToast = useToastStore((s) => s.addToast);

  const infraServices = useServicesHealthStore(selectInfraServices);
  const appServices = useServicesHealthStore(selectAppServices);
  const lastChecked = useServicesHealthStore(selectLastChecked);

  const [isLoading, setIsLoading] = useState(true);
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [localInfra, setLocalInfra] = useState(infraServices);
  const [localApp, setLocalApp] = useState(appServices);
  const [extraApp, setExtraApp] = useState<Record<string, ServiceStatus> | null>(null);
  const [extraReasons, setExtraReasons] = useState<Record<string, string>>({});
  const [localServiceNames, setLocalServiceNames] = useState<Record<string, string> | null>(null);
  const [localDeployment, setLocalDeployment] = useState<Deployment | null>(null);
  const [localLastChecked, setLocalLastChecked] = useState(lastChecked);
  const [agentHarness, setAgentHarness] = useState<AgentHarnessHealth | null>(null);
  const [localWarnings, setLocalWarnings] = useState<string[]>([]);
  const [vectorDbMemory, setVectorDbMemory] = useState<VectorDbMemoryReport | null>(null);
  // Each refresh starts a new memory request; only the latest may set the state.
  const memoryRequest = useRef(0);
  const extraRequest = useRef(0);

  const infraServiceList = useMemo(
    () => buildInfraServices(localDeployment, localInfra, t),
    [localDeployment, localInfra, t],
  );
  // Each answer stands alone: the main services stay authoritative for their own keys.
  const appStatuses = useMemo<AppServices | null>(
    () => (localApp || extraApp ? ({ ...extraApp, ...localApp } as AppServices) : null),
    [localApp, extraApp],
  );
  const appServiceList = useMemo(
    () => buildAppServices(t, appStatuses, extraReasons),
    [t, appStatuses, extraReasons],
  );

  useEffect(() => {
    if (isProfileInitialized && isAdmin === false) {
      router.replace('/workspace/general');
    }
  }, [isProfileInitialized, isAdmin, router]);

  // Advisory and slower than the health checks (it reads every collection), so
  // it never holds up the status rows.
  const fetchVectorDbMemory = useCallback(async () => {
    const request = ++memoryRequest.current;
    const report = await getVectorDbMemoryReport();
    if (request === memoryRequest.current) setVectorDbMemory(report);
  }, []);

  // Added checks for an admin: kept apart from the health store the app's gates read, and
  // never waited on by the main rows.
  const fetchExtraServices = useCallback(async () => {
    const request = ++extraRequest.current;
    let services: Record<string, ServiceStatus> | null = null;
    let reasons: Record<string, string> = {};
    try {
      const { data } = await apiClient.get('/api/v1/health/services/extra', { suppressErrorToast: true });
      services = data?.services ?? null;
      reasons = data?.reasons ?? {};
    } catch {
      services = null;
    }
    if (request === extraRequest.current) {
      setExtraApp(services);
      setExtraReasons(reasons);
    }
  }, []);

  const fetchHealth = useCallback(async (showToast = false) => {
    void fetchVectorDbMemory();
    void fetchExtraServices();
    try {
      const [infraResp, servicesResp] = await Promise.allSettled([
        apiClient.get('/api/v1/health', { suppressErrorToast: true }),
        apiClient.get('/api/v1/health/services', { suppressErrorToast: true }),
      ]);

      const infraData = infraResp.status === 'fulfilled' ? infraResp.value.data : null;
      const servicesData = servicesResp.status === 'fulfilled' ? servicesResp.value.data : null;

      setLocalInfra(infraData?.services ?? null);
      setLocalApp(servicesData?.services ?? null);
      setLocalServiceNames(infraData?.serviceNames ?? null);
      setLocalDeployment(infraData?.deployment ?? null);
      setAgentHarness(agentHarnessHealthOf(infraData?.agentHarness));
      setLocalWarnings(readHealthWarnings(infraData?.warnings));
      setLocalLastChecked(Date.now());

      // Either health route answers 200 even when services are down, so a rejection means the
      // check itself failed. Both calls are quiet: say why, not that services are unhealthy.
      const failedCheck = [infraResp, servicesResp].find((r) => r.status === 'rejected');
      if (showToast && failedCheck?.status === 'rejected') {
        toastApiFailure(failedCheck.reason, t('workspace.services.fetchFailed'));
      } else if (showToast) {
        const allHealthy = infraData?.status === 'healthy' && servicesData?.status === 'healthy';
        addToast({
          variant: allHealthy ? 'success' : 'warning',
          title: allHealthy ? t('workspace.services.allHealthy') : t('workspace.services.someUnhealthy'),
        });
      }
    } catch (err: unknown) {
      if (showToast) toastApiFailure(err, t('workspace.services.fetchFailed'));
    } finally {
      setIsLoading(false);
      setIsRefreshing(false);
    }
  }, [addToast, t, fetchVectorDbMemory, fetchExtraServices]);

  useEffect(() => {
    if (!isProfileInitialized || isAdmin === false) return;
    fetchHealth();
  }, [isProfileInitialized, isAdmin, fetchHealth]);

  const handleRefresh = useCallback(() => {
    setIsRefreshing(true);
    fetchHealth(true);
  }, [fetchHealth]);

  if (!isProfileInitialized || isAdmin === false) {
    return null;
  }

  if (isLoading) {
    return (
      <ServicesSkeleton label={t('workspace.services.loading')} />
    );
  }

  const lastCheckedLabel = localLastChecked
    ? t('workspace.services.lastChecked', { time: new Date(localLastChecked).toLocaleTimeString(appLocale()) })
    : null;

  return (
    <Box style={{ height: '100%', overflowY: 'auto', background: 'linear-gradient(180deg, var(--olive-2) 0%, var(--olive-1) 100%)' }}>
      <SettingsPageContainer>
        {/* ── Page header ── */}
        <Flex align="start" justify="between" wrap="wrap" gap="3" style={{ marginBottom: 24 }}>
          <Box style={{ flex: '1 1 240px', minWidth: 0 }}>
            <Heading size="5" weight="medium" style={{ color: 'var(--slate-12)' }}>
              {t('workspace.services.pageTitle')}
            </Heading>
            <Text size="2" style={{ color: 'var(--slate-11)', marginTop: 4, display: 'block' }}>
              {t('workspace.services.pageSubtitle')}
            </Text>
          </Box>

          <Flex align="center" gap="3">
            {lastCheckedLabel && (
              <Text size="1" style={{ color: 'var(--slate-11)' }}>
                {lastCheckedLabel}
              </Text>
            )}
            <Button
              variant="outline"
              color="gray"
              size="2"
              className="touch-hit"
              onClick={handleRefresh}
              disabled={isRefreshing}
              style={{ cursor: isRefreshing ? 'wait' : 'pointer', flexShrink: 0, gap: 6 }}
            >
              <span
                className="material-icons-outlined"
                style={{
                  fontSize: 15,
                  animation: isRefreshing ? 'spin 1s linear infinite' : undefined,
                }}
              >
                refresh
              </span>
              {isRefreshing ? t('workspace.services.checking') : t('workspace.services.checkNow')}
            </Button>
          </Flex>
        </Flex>

        <HealthWarnings warnings={localWarnings} />

        {/* ── Infrastructure Services section ── */}
        <Flex
          direction="column"
          style={{
            border: '1px solid var(--slate-5)',
            borderRadius: 'var(--radius-2)',
            backgroundColor: 'var(--slate-2)',
            marginBottom: 20,
          }}
        >
          {/* Section header */}
          <Box style={{ padding: '14px 16px', borderBottom: '1px solid var(--slate-5)' }}>
            <Text size="3" weight="medium" style={{ color: 'var(--slate-12)', display: 'block' }}>
              {t('workspace.services.infraSection')}
            </Text>
            <Text
              size="1"
              style={{ color: 'var(--slate-11)', display: 'block', marginTop: 2, fontWeight: 300 }}
            >
              {t('workspace.services.infraSubtitle')}
            </Text>
          </Box>

          {/* Service rows */}
          <Flex direction="column" gap="2" style={{ padding: '12px 14px' }}>
            {infraServiceList.map((meta) => (
              <React.Fragment key={meta.key}>
                <ServiceRow
                  meta={meta}
                  status={localInfra?.[meta.key as keyof typeof localInfra]}
                  displayName={localServiceNames?.[meta.key]}
                />
                {meta.key === 'vectorDb' && <VectorDbMemoryWarning report={vectorDbMemory} />}
              </React.Fragment>
            ))}
          </Flex>
        </Flex>

        {/* ── Application Services section ── */}
        <Flex
          direction="column"
          style={{
            border: '1px solid var(--slate-5)',
            borderRadius: 'var(--radius-2)',
            backgroundColor: 'var(--slate-2)',
            marginBottom: 20,
          }}
        >
          {/* Section header */}
          <Box style={{ padding: '14px 16px', borderBottom: '1px solid var(--slate-5)' }}>
            <Text size="3" weight="medium" style={{ color: 'var(--slate-12)', display: 'block' }}>
              {t('workspace.services.appSection')}
            </Text>
            <Text
              size="1"
              style={{ color: 'var(--slate-11)', display: 'block', marginTop: 2, fontWeight: 300 }}
            >
              {t('workspace.services.appSubtitle')}
            </Text>
          </Box>

          {/* Service rows */}
          <Flex direction="column" gap="2" style={{ padding: '12px 14px' }}>
            {appServiceList.map((meta) => (
              <ServiceRow
                key={meta.key}
                meta={meta}
                status={appStatuses?.[meta.key]}
              />
            ))}
            <AgentHarnessHealthRow health={agentHarness} />
          </Flex>
        </Flex>

        {/* ── Info callout ── */}
        <Flex
          align="start"
          gap="3"
          style={{
            backgroundColor: 'var(--accent-2)',
            border: '1px solid var(--accent-6)',
            borderRadius: 'var(--radius-1)',
            padding: '12px 16px',
          }}
        >
          <Box style={{ flexShrink: 0, marginTop: 2 }}>
            <MaterialIcon name="info" size={16} color="var(--accent-11)" />
          </Box>
          <Flex direction="column" gap="1">
            <Text size="2" weight="medium" style={{ color: 'var(--slate-12)' }}>
              {t('workspace.services.policyTitle')}
            </Text>
            <Text size="1" style={{ color: 'var(--slate-11)', lineHeight: '16px', fontWeight: 300 }}>
              {t('workspace.services.policyDescription')}
            </Text>
          </Flex>
        </Flex>
      </SettingsPageContainer>
    </Box>
  );
}
