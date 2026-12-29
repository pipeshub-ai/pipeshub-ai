'use client';

import React, { useCallback, useEffect, useMemo, useState } from 'react';
import useSWR from 'swr';
import { Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { toast } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { claimStoredSettingsError, type StoredSettingsErrorKind } from '@/lib/api/stored-settings-error';
import { SWR_POLICY } from '@/lib/api/swr-cache';
import { DestructiveTypedConfirmationDialog } from '@/app/(main)/workspace/components';
import { AI_MODEL_KEYS, AIModelsApi } from '../api';
import type { AIModelProvider, CapabilitySection, ConfiguredModel } from '../types';
import { CAPABILITY_TO_MODEL_TYPE } from '../types';
import { readConfiguredModels } from '../configured-models';
import type { MainSection } from '../store';
import { ModelConfigDialog, type ModelConfigSaveResult } from '../components/model-config-dialog';
import { RotateCredentialsDialog } from '../components/rotate-credentials-dialog';
import { IdentityForwardingDialog } from '../components/identity-forwarding-dialog';
import { IdentityPolicyDialog } from '../components/identity-policy-dialog';

// Stable empties: callers run effects on these values.
const EMPTY_PROVIDERS: AIModelProvider[] = [];
const EMPTY_MODELS: Record<string, ConfiguredModel[]> = {};

interface UseAiModelsManagerOptions {
  enabled?: boolean;
  registryCapability?: string;
  initialCapabilitySection?: CapabilitySection;
  orderProviders?: (providers: AIModelProvider[]) => AIModelProvider[];
  onProvidersLoaded?: (providers: AIModelProvider[]) => void;
  providerErrorKey: string;
  modelsErrorKey: string;
  setDefaultSuccessKey?: string;
  setDefaultErrorKey?: string;
  onModelSaved?: (result: ModelConfigSaveResult) => void;
}

export function useAiModelsManager({
  enabled = true,
  registryCapability,
  initialCapabilitySection = 'text_generation',
  orderProviders,
  onProvidersLoaded,
  providerErrorKey,
  modelsErrorKey,
  setDefaultSuccessKey = 'workspace.aiModels.toastDefaultUpdated',
  setDefaultErrorKey = 'workspace.aiModels.toastDefaultError',
  onModelSaved,
}: UseAiModelsManagerOptions) {
  const { t } = useTranslation();
  const registry = useSWR(
    enabled ? AI_MODEL_KEYS.registry(registryCapability) : null,
    () => AIModelsApi.getRegistry(registryCapability ? { capability: registryCapability } : undefined),
    SWR_POLICY.sessionStable,
  );
  const models = useSWR(enabled ? AI_MODEL_KEYS.all : null, () => AIModelsApi.getAllModels(), SWR_POLICY.sessionStable);
  const providers = useMemo(() => {
    const list = registry.data?.providers ?? EMPTY_PROVIDERS;
    return orderProviders ? orderProviders(list) : list;
  }, [registry.data, orderProviders]);
  const configuredModels = useMemo(
    () => (models.data?.models ? readConfiguredModels(models.data.models) : EMPTY_MODELS),
    [models.data],
  );
  const [searchQuery, setSearchQuery] = useState('');
  const [mainSection, setMainSection] = useState<MainSection>('providers');
  const [capabilitySection, setCapabilitySection] = useState<CapabilitySection>(initialCapabilitySection);
  const [dialogOpen, setDialogOpen] = useState(false);
  const [dialogMode, setDialogMode] = useState<'add' | 'edit'>('add');
  const [dialogProvider, setDialogProvider] = useState<AIModelProvider | null>(null);
  const [dialogCapability, setDialogCapability] = useState<string | null>(null);
  const [dialogEditModel, setDialogEditModel] = useState<ConfiguredModel | null>(null);
  const [deleteDialogOpen, setDeleteDialogOpen] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<{
    modelType: string;
    modelKey: string;
    modelName: string;
  } | null>(null);
  const [isDeleting, setIsDeleting] = useState(false);
  const [rotateTarget, setRotateTarget] = useState<ConfiguredModel | null>(null);
  const [identityTarget, setIdentityTarget] = useState<ConfiguredModel | null>(null);
  const [identityPolicyOpen, setIdentityPolicyOpen] = useState(false);
  // Stored settings that cannot be read (SECRET_KEY) or were changed by someone else: shown, never treated as "none".
  const [settingsError, setSettingsError] = useState<StoredSettingsErrorKind | null>(null);
  // Set by the banner's "Replace stored settings": the provider grid is offered over the unreadable models, and the
  // add dialog opens in replace mode (every secret field required, saved as an explicit replacement).
  const [replacing, setReplacing] = useState(false);

  // Each response or failure is reported once, not again on every new callback identity.
  useEffect(() => {
    if (registry.data) onProvidersLoaded?.(registry.data.providers ?? EMPTY_PROVIDERS);
  }, [registry.data]);

  useEffect(() => {
    if (!registry.error) return;
    toastApiFailure(registry.error, t(providerErrorKey));
    onProvidersLoaded?.(EMPTY_PROVIDERS);
  }, [registry.error]);

  useEffect(() => {
    if (!models.error) return;
    const kind = claimStoredSettingsError(models.error);
    if (kind) setSettingsError(kind);
    else toastApiFailure(models.error, t(modelsErrorKey));
  }, [models.error]);

  // A read that succeeds again clears the banner, also when it returns the same models as before the failure (SWR then
  // keeps the old data object, so only the error going away shows it).
  useEffect(() => {
    if (models.data && !models.error) setSettingsError(null);
  }, [models.data, models.error]);

  // Explicit Refresh only: writes through AIModelsApi refresh the cache themselves.
  const { mutate: mutateRegistry } = registry;
  const { mutate: mutateModels } = models;
  const loadProviders = useCallback(() => mutateRegistry(), [mutateRegistry]);
  const loadModels = useCallback(() => mutateModels(), [mutateModels]);

  const openAdd = useCallback((provider: AIModelProvider, capability: string) => {
    setDialogMode('add');
    setDialogProvider(provider);
    setDialogCapability(capability);
    setDialogEditModel(null);
    setDialogOpen(true);
  }, []);

  const openEdit = useCallback((provider: AIModelProvider, capability: string, model: ConfiguredModel) => {
    setDialogMode('edit');
    setDialogProvider(provider);
    setDialogCapability(capability);
    setDialogEditModel(model);
    setDialogOpen(true);
  }, []);

  const closeDialog = useCallback(() => {
    setDialogOpen(false);
    setDialogProvider(null);
    setDialogCapability(null);
    setDialogEditModel(null);
  }, []);

  const handleSetDefault = useCallback(async (modelType: string, modelKey: string) => {
    try {
      await AIModelsApi.setDefault(modelType, modelKey);
      toast.success(t(setDefaultSuccessKey));
    } catch (error: unknown) {
      const kind = claimStoredSettingsError(error);
      if (kind) setSettingsError(kind);
      else toastApiFailure(error, t(setDefaultErrorKey));
    }
  }, [setDefaultErrorKey, setDefaultSuccessKey, t]);

  const openDelete = useCallback((modelType: string, modelKey: string, modelName: string) => {
    setDeleteTarget({ modelType, modelKey, modelName });
    setDeleteDialogOpen(true);
  }, []);

  const handleDelete = useCallback(async () => {
    if (!deleteTarget) return;
    setIsDeleting(true);
    try {
      await AIModelsApi.deleteProvider(deleteTarget.modelType, deleteTarget.modelKey);
      toast.success(t('workspace.aiModels.toastDeleted', { name: deleteTarget.modelName }));
      setDeleteDialogOpen(false);
      setDeleteTarget(null);
    } catch (error: unknown) {
      const kind = claimStoredSettingsError(error);
      if (kind) {
        setSettingsError(kind);
        setDeleteDialogOpen(false);
        setDeleteTarget(null);
        return;
      }
      // A quiet call: the reason and reference show here; technical text never does.
      toastApiFailure(error, t('workspace.aiModels.toastDeleteError'));
    } finally {
      setIsDeleting(false);
    }
  }, [deleteTarget, t]);

  const existingModelsCount = useMemo(() => {
    if (dialogMode !== 'add' || !dialogCapability) return 0;
    const modelType = CAPABILITY_TO_MODEL_TYPE[dialogCapability];
    if (!modelType) return 0;
    return configuredModels[modelType]?.length ?? 0;
  }, [configuredModels, dialogCapability, dialogMode]);

  const deleteKeyword = deleteTarget?.modelName ?? '';

  const dialogs = (
    <>
      <ModelConfigDialog
        open={dialogOpen}
        mode={dialogMode}
        provider={dialogProvider}
        capability={dialogCapability}
        editModel={dialogEditModel}
        existingModelsCount={existingModelsCount}
        replaceUnreadable={replacing && dialogMode === 'add'}
        onClose={closeDialog}
        onSaved={(result) => {
          onModelSaved?.(result);
          setReplacing(false);
        }}
      />
      <DestructiveTypedConfirmationDialog
        open={deleteDialogOpen}
        onOpenChange={(open) => {
          if (!open) {
            setDeleteDialogOpen(false);
            setDeleteTarget(null);
          }
        }}
        heading={t('workspace.aiModels.deleteDialogTitle')}
        body={
          <Text size="2" style={{ color: 'var(--text-primary)', lineHeight: '20px' }}>
            {t('workspace.aiModels.deleteTypedConfirmBody', { name: deleteKeyword })}
          </Text>
        }
        confirmationKeyword={deleteKeyword}
        confirmInputLabel={t('workspace.aiModels.typeModelNameToConfirm', { keyword: deleteKeyword })}
        primaryButtonText={t('workspace.aiModels.delete')}
        cancelLabel={t('workspace.aiModels.cancel')}
        isLoading={isDeleting}
        confirmLoadingLabel={t('action.deleting')}
        onConfirm={() => void handleDelete()}
      />
      <RotateCredentialsDialog model={rotateTarget} onClose={() => setRotateTarget(null)} />
      <IdentityForwardingDialog model={identityTarget} onClose={() => setIdentityTarget(null)} />
      <IdentityPolicyDialog open={identityPolicyOpen} onClose={() => setIdentityPolicyOpen(false)} />
    </>
  );

  return {
    providers,
    configuredModels,
    loadingProviders: registry.isLoading,
    loadingModels: models.isLoading,
    modelsLoaded: models.data !== undefined || models.error !== undefined,
    isLoading: registry.isLoading || models.isLoading,
    /** The list on screen could not be read; stored settings that cannot be read have their own note. */
    loadFailed:
      mainSection === 'providers'
        ? Boolean(registry.error) && !registry.data
        : Boolean(models.error) && !models.data && !settingsError,
    searchQuery,
    setSearchQuery,
    mainSection,
    setMainSection,
    capabilitySection,
    setCapabilitySection,
    loadProviders,
    loadModels,
    openAdd,
    openEdit,
    openDelete,
    openRotate: setRotateTarget,
    openIdentityForwarding: setIdentityTarget,
    openIdentityPolicy: () => setIdentityPolicyOpen(true),
    handleSetDefault,
    settingsError,
    replacing,
    startReplace: () => setReplacing(true),
    cancelReplace: () => setReplacing(false),
    dialogOpen,
    dialogs,
  };
}
