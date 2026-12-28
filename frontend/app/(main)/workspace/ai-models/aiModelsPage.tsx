'use client';

import React, { useEffect } from 'react';
import { Button, Flex, Heading } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { useRouter } from 'next/navigation';
import { ServiceGate } from '@/app/components/ui/service-gate';
import { useUserStore, selectIsAdmin, selectIsProfileInitialized } from '@/lib/store/user-store';
import {
  StoredSettingsBanner,
  StoredSettingsReplacingNote,
  useStoredSettingsShownInline,
} from '@/app/components/stored-settings-banner';
import { SettingsPageContainer } from '@/app/(main)/workspace/components/settings-page-container';
import { ProviderGrid, ModelRolesSection } from './components';
import { Fold } from '@/app/components/ui/fold';
import { ModeCardRow } from './components/ai-mode';
import { useAiModelsManager } from './hooks/use-ai-models-manager';
import { useAiMode } from './hooks/use-ai-mode';
import { AI_MODE_OVERRIDE_SPECS } from './ai-mode-contract';

export default function AIModelsPage() {
  const { t } = useTranslation();
  const router = useRouter();
  const isAdmin = useUserStore(selectIsAdmin);
  const isProfileInitialized = useUserStore(selectIsProfileInitialized);
  const manager = useAiModelsManager({
    enabled: isProfileInitialized && isAdmin === true,
    providerErrorKey: 'workspace.aiModels.toastLoadProvidersError',
    modelsErrorKey: 'workspace.aiModels.toastLoadModelsError',
  });
  const aiMode = useAiMode(isProfileInitialized && isAdmin === true);

  // Every stored-settings error on this page is shown in place (the note, or the model dialog), never also as a toast.
  useStoredSettingsShownInline();

  useEffect(() => {
    if (isProfileInitialized && isAdmin === false) {
      router.replace('/workspace/general');
    }
  }, [isProfileInitialized, isAdmin, router]);

  if (!isProfileInitialized || isAdmin === false) return null;

  // Models that are stored but cannot be read are not "no models": say so and offer nothing to save over them.
  // An admin may replace them: the banner opens the provider grid, and the add dialog saves an explicit replacement.
  if (manager.settingsError === 'unreadable' && !manager.replacing) {
    return (
      <ServiceGate services={['query']}>
        <SettingsPageContainer>
          <Flex direction="column" gap="5">
            <Heading size="5" weight="medium" style={{ color: 'var(--gray-12)' }}>
              {t('workspace.aiModels.title')}
            </Heading>
            <StoredSettingsBanner kind={manager.settingsError} onReplace={manager.startReplace} />
          </Flex>
        </SettingsPageContainer>
      </ServiceGate>
    );
  }

  return (
    <ServiceGate services={['query']}>
      <ProviderGrid
        headerActions={
          manager.capabilitySection === 'text_generation' && !manager.replacing ? (
            <Button type="button" variant="outline" color="gray" size="2" onClick={manager.openIdentityPolicy}>
              {t('workspace.aiModels.identityPolicy.open')}
            </Button>
          ) : null
        }
        belowHeader={
          manager.replacing ? (
            <StoredSettingsReplacingNote />
          ) : (
            <>
              <StoredSettingsBanner kind={manager.settingsError} />
              <ModeCardRow
                status={aiMode.status}
                loading={aiMode.loading}
                error={aiMode.error}
                onReload={() => void aiMode.reload()}
                configuredModels={manager.configuredModels}
                overrideSpecs={AI_MODE_OVERRIDE_SPECS}
              />
              <Fold open={manager.capabilitySection === 'text_generation'}>
                <ModelRolesSection configuredModels={manager.configuredModels} />
              </Fold>
            </>
          )
        }
        providers={manager.providers}
        configuredModels={manager.configuredModels}
        searchQuery={manager.searchQuery}
        onSearchChange={manager.setSearchQuery}
        mainSection={manager.mainSection}
        onMainSectionChange={manager.setMainSection}
        capabilitySection={manager.capabilitySection}
        onCapabilitySectionChange={manager.setCapabilitySection}
        onAdd={manager.openAdd}
        onEdit={manager.openEdit}
        onSetDefault={manager.handleSetDefault}
        onDelete={manager.openDelete}
        onRotate={manager.openRotate}
        onIdentityForwarding={manager.openIdentityForwarding}
        isLoading={manager.isLoading}
        loadFailed={manager.loadFailed}
        onRefresh={() => {
          void manager.loadProviders();
          void manager.loadModels();
          void aiMode.reload();
        }}
      />
      {manager.dialogs}
    </ServiceGate>
  );
}
