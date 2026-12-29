'use client';

import { ServicesSkeleton } from '@/app/(main)/workspace/components/settings-skeletons';
import React, { useEffect, useCallback, useState, useMemo, useRef } from 'react';
import { useRouter } from 'next/navigation';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import { Box, Flex, Text } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { Button } from '@/app/components/ui/button';
import { IconTile } from '@/app/components/ui/icon-tile';
import { Notice } from '@/app/components/ui/notice';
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
import { SettingsPageHeader } from '@/app/(main)/workspace/components/settings-page-header';
import { SettingsItem, SettingsSection } from '@/app/(main)/workspace/components/settings-section';
import { appLocale } from '@/lib/utils/app-locale';

// ========================================
// Service metadata
// ========================================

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
      <Badge>{t('workspace.services.statusUnknown')}</Badge>
    );
  }
  if (status === 'healthy') {
    return (
      <Badge tone="success">{t('workspace.services.statusHealthy')}</Badge>
    );
  }
  return (
    <Badge tone="danger">{t('workspace.services.statusUnhealthy')}</Badge>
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
    <SettingsItem
      icon={
        meta.logoSlug ? (
          <IconTile>
            <img src={`/icons/logos/${meta.logoSlug}.svg`} alt="" style={{ width: 20, height: 20, objectFit: 'contain' }} />
          </IconTile>
        ) : (
          <IconTile icon={meta.icon} />
        )
      }
      title={displayName || meta.label}
      description={
        <>
          {meta.description}
          <ServiceReason text={meta.reason} />
        </>
      }
    >
      <ServiceStatusBadge status={status} />
    </SettingsItem>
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
    <Box style={{ height: '100%', overflowY: 'auto' }}>
      <SettingsPageContainer>
        <SettingsPageHeader
          title={t('workspace.services.pageTitle')}
          subtitle={t('workspace.services.pageSubtitle')}
          actions={
            <>
              {lastCheckedLabel && (
                <Text size="1" className="figures" style={{ color: 'var(--text-secondary)' }}>
                  {lastCheckedLabel}
                </Text>
              )}
              <Button
                intent="secondary"
                icon="refresh"
                onClick={handleRefresh}
                loading={isRefreshing}
                loadingLabel={t('workspace.services.checking')}
              >
                {t('workspace.services.checkNow')}
              </Button>
            </>
          }
        />

        <Flex direction="column" gap="5">
          <HealthWarnings warnings={localWarnings} />

          <SettingsSection
            title={t('workspace.services.infraSection')}
            description={t('workspace.services.infraSubtitle')}
            gap="2"
          >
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
          </SettingsSection>

          <SettingsSection
            title={t('workspace.services.appSection')}
            description={t('workspace.services.appSubtitle')}
            gap="2"
          >
            {appServiceList.map((meta) => (
              <ServiceRow key={meta.key} meta={meta} status={appStatuses?.[meta.key]} />
            ))}
            <AgentHarnessHealthRow health={agentHarness} />
          </SettingsSection>

          <Notice title={t('workspace.services.policyTitle')}>{t('workspace.services.policyDescription')}</Notice>
        </Flex>
      </SettingsPageContainer>
    </Box>
  );
}
