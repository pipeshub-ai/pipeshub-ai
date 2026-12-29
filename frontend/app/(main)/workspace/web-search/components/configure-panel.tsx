'use client';

import { PasswordRevealButton } from '@/app/components/ui/password-reveal-button';
import { useTranslation } from 'react-i18next';
import React, { useEffect, useId, useState, useCallback, useRef } from 'react';
import { Flex, Text, TextField } from '@radix-ui/themes';
import { Notice } from '@/app/components/ui/notice';
import { ProviderInUse } from './provider-in-use';
import { SettingsSection } from '@/app/(main)/workspace/components/settings-section';
import { Button } from '@/app/components/ui/button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ShowStoredValuesButton } from '@/app/components/ui/show-stored-values-button';
import { WorkspaceRightPanel } from '../../components/workspace-right-panel';
import { ConfirmationDialog } from '../../components/confirmation-dialog';
import { InheritedConfigNotice } from '@/config';
import { getUserFacingErrorMessage } from '@/lib/api/api-error';
import { CONFIG_SECRET_PLACEHOLDER } from '@/lib/constants/config-secret-placeholder';
import { useRevealScope, useSecretRevealAvailable } from '@/lib/hooks/use-secret-reveal-available';
import { WebSearchApi } from '../api';
import type {
  ConfigurableProvider,
  WebSearchProviderMeta,
  ConfiguredWebSearchProvider,
  WebSearchProviderAgentUsage,
} from '../types';
import { SecretTextField } from '@/app/components/ui/secret-text-field';

// ========================================
// Types
// ========================================

interface ConfigurePanelProps {
  open: boolean;
  provider: ConfigurableProvider | null;
  providerMeta: WebSearchProviderMeta | null;
  existingProvider: ConfiguredWebSearchProvider | null;
  inherited?: boolean;
  onClose: () => void;
  onSaveSuccess: (params: { provider: ConfigurableProvider; isEdit: boolean }) => void;
  onDeleteSuccess: (params: {
    provider: ConfigurableProvider;
    wasDefault: boolean;
  }) => void;
}

// ========================================
// Component
// ========================================

export function ConfigurePanel({
  open,
  provider,
  providerMeta,
  existingProvider,
  inherited = false,
  onClose,
  onSaveSuccess,
  onDeleteSuccess,
}: ConfigurePanelProps) {
  const { t } = useTranslation();
  const fieldId = useId();
  const [values, setValues] = useState<Record<string, string>>({});
  const [showKey, setShowKey] = useState(false);
  const apiKey = values.apiKey ?? '';
  const setApiKey = (update: string | ((prev: string) => string)) =>
    setValues((prev) => ({
      ...prev,
      apiKey: typeof update === 'function' ? update(prev.apiKey ?? '') : update,
    }));
  const fields = providerMeta?.fields ?? [];
  const missingRequired = fields.some((field) => field.required && !(values[field.key] ?? '').trim());
  const revealAvailable = useSecretRevealAvailable(open);
  const [isSaving, setIsSaving] = useState(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [deleteDialogOpen, setDeleteDialogOpen] = useState(false);
  const [isDeleting, setIsDeleting] = useState(false);
  const [deleteUsageAgents, setDeleteUsageAgents] = useState<WebSearchProviderAgentUsage[]>([]);
  const [isCheckingUsage, setIsCheckingUsage] = useState(false);
  const usageCheckedRef = useRef(false);

  const isEdit = !!existingProvider;

  useEffect(() => {
    if (!open) return;
    setValues({ ...(existingProvider?.configuration ?? {}) });
    setShowKey(false);
    setErrorMessage(null);
    setIsSaving(false);
    setIsDeleting(false);
    setDeleteDialogOpen(false);
    setDeleteUsageAgents([]);
    setIsCheckingUsage(false);
    usageCheckedRef.current = false;
  }, [open, existingProvider]);

  const handleOpen = useCallback(
    (isOpen: boolean) => {
      if (!isOpen && !isSaving && !isDeleting) {
        onClose();
      }
    },
    [onClose, isSaving, isDeleting],
  );

  const [isRevealing, setIsRevealing] = useState(false);
  const canReveal =
    revealAvailable && !inherited && Boolean(existingProvider) && apiKey === CONFIG_SECRET_PLACEHOLDER;
  const beginReveal = useRevealScope(`${open}:${existingProvider?.providerKey ?? ''}`);

  // Swaps the placeholder for the stored key, unless the user already typed a new one.
  const handleReveal = async () => {
    if (!existingProvider) return;
    const stillCurrent = beginReveal();
    setIsRevealing(true);
    try {
      const stored = await WebSearchApi.revealProviderApiKey(existingProvider.providerKey);
      if (stored && stillCurrent()) {
        setApiKey((prev) => (prev === CONFIG_SECRET_PLACEHOLDER ? stored : prev));
        setShowKey(true);
      }
    } catch {
      // The field keeps its placeholder, which still saves correctly.
    } finally {
      setIsRevealing(false);
    }
  };

  const handleSave = async () => {
    if (!provider || !providerMeta || missingRequired) return;

    setIsSaving(true);
    setErrorMessage(null);

    try {
      const configuration = Object.fromEntries(
        fields
          .map((field) => [field.key, (values[field.key] ?? '').trim()] as const)
          .filter(([, value]) => value),
      );
      const providerData = {
        provider,
        configuration,
        isDefault: existingProvider?.isDefault ?? false,
      };

      if (existingProvider) {
        await WebSearchApi.updateProvider(existingProvider.providerKey, providerData);
      } else {
        await WebSearchApi.addProvider(providerData);
      }

      onSaveSuccess({ provider, isEdit });
      onClose();
    } catch (err) {
      setErrorMessage(getUserFacingErrorMessage(err, t('workspace.webSearch.toasts.saveProviderError')));
    } finally {
      setIsSaving(false);
    }
  };

  const handleDelete = async () => {
    if (!provider || !existingProvider) return;
    setIsDeleting(true);
    setErrorMessage(null);
    try {
      await WebSearchApi.deleteProvider(existingProvider.providerKey);
      onDeleteSuccess({
        provider,
        wasDefault: existingProvider.isDefault,
      });
      setDeleteDialogOpen(false);
      onClose();
    } catch (err) {
      setErrorMessage(getUserFacingErrorMessage(err, t('workspace.webSearch.toasts.deleteError')));
      setDeleteDialogOpen(false);
    } finally {
      setIsDeleting(false);
    }
  };

  if (!provider || !providerMeta) return null;

  const docButton = (
    <Button intent="secondary" size="sm" icon="open_in_new" onClick={() => window.open(providerMeta.docUrl, '_blank')}>
      {t('workspace.bots.documentation')}
    </Button>
  );

  const headerIcon =
    providerMeta.iconType === 'image' ? (
      <img
        src={providerMeta.icon}
        alt={providerMeta.label}
        style={{ width: 20, height: 20, objectFit: 'contain' }}
      />
    ) : (
      <MaterialIcon name={providerMeta.icon} size={20} color="var(--text-primary)" />
    );

  return (
    <>
      <WorkspaceRightPanel
        open={open}
        onOpenChange={handleOpen}
        title={providerMeta.label}
        icon={headerIcon}
        headerActions={docButton}
        primaryLabel={isEdit ? 'Update' : 'Save'}
        secondaryLabel="Cancel"
        primaryDisabled={missingRequired}
        primaryLoading={isSaving}
        onPrimaryClick={handleSave}
        onSecondaryClick={() => handleOpen(false)}
      >
        <Flex direction="column" gap="4">
          <Text size="2" style={{ color: 'var(--text-secondary)' }}>
            {t(providerMeta.descriptionKey)}
          </Text>

          <InheritedConfigNotice show={isEdit && inherited} />

          {isEdit && !inherited && (
            <Notice>
              {existingProvider?.isDefault
                ? 'This provider is currently set as default. Updating the API key will keep it as default.'
                : 'Editing an existing configuration. Changes take effect immediately after saving.'}
            </Notice>
          )}

          {fields.map((field) =>
            field.key === 'apiKey' ? (
              <Flex key={field.key} direction="column" gap="1">
                <Flex align="center" justify="between" gap="3">
                  <Text id={`${fieldId}-${field.key}`} size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
                    {field.label}
                  </Text>
                  {canReveal ? (
                    <ShowStoredValuesButton
                      loading={isRevealing}
                      disabled={isSaving || isDeleting}
                      onClick={() => void handleReveal()}
                    />
                  ) : null}
                </Flex>
                <SecretTextField
                  masked={!showKey}
                  aria-labelledby={`${fieldId}-${field.key}`}
                  placeholder={field.placeholder}
                  value={apiKey}
                  onChange={(e) => setApiKey(e.target.value)}
                  disabled={isSaving || isDeleting}
                >
                  <TextField.Slot>
                    <MaterialIcon name="key" size={16} color="var(--text-secondary)" />
                  </TextField.Slot>
                  <TextField.Slot side="right">
                    <PasswordRevealButton shown={showKey} onToggle={() => setShowKey((v) => !v)} />
                  </TextField.Slot>
                </SecretTextField>
                {field.helperText && (
                  <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                    {field.helperText}
                  </Text>
                )}
              </Flex>
            ) : (
              <Flex key={field.key} direction="column" gap="1">
                <Text id={`${fieldId}-${field.key}`} size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
                  {field.label}
                </Text>
                <TextField.Root
                  type="url"
                  aria-labelledby={`${fieldId}-${field.key}`}
                  placeholder={field.placeholder}
                  value={values[field.key] ?? ''}
                  onChange={(e) => setValues((prev) => ({ ...prev, [field.key]: e.target.value }))}
                  disabled={isSaving || isDeleting}
                >
                  <TextField.Slot>
                    <MaterialIcon name="link" size={16} color="var(--text-secondary)" />
                  </TextField.Slot>
                </TextField.Root>
                {field.helperText && (
                  <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                    {field.helperText}
                  </Text>
                )}
              </Flex>
            ),
          )}

          {errorMessage && (
            <Notice tone="danger" role="alert">
              {errorMessage}
            </Notice>
          )}

          {isEdit && (
            <SettingsSection
              title="Danger zone"
              description="Remove this provider's configuration. If it is the default, the next search provider you added becomes the default, or DuckDuckGo if there is none."
            >
              <Flex>
                <Button
                  intent="dangerQuiet"
                  size="sm"
                  icon="delete"
                  onClick={async () => {
                    if (!provider || !existingProvider) return;
                    setDeleteDialogOpen(true);
                    if (!usageCheckedRef.current) {
                      setIsCheckingUsage(true);
                      try {
                        const agents = await WebSearchApi.getProviderUsage(existingProvider.provider);
                        setDeleteUsageAgents(agents);
                      } finally {
                        setIsCheckingUsage(false);
                        usageCheckedRef.current = true;
                      }
                    }
                  }}
                  disabled={isSaving || isDeleting}
                >
                  Delete provider
                </Button>
              </Flex>
            </SettingsSection>
          )}
        </Flex>
      </WorkspaceRightPanel>

      <ConfirmationDialog
        open={deleteDialogOpen}
        onOpenChange={(open) => {
          setDeleteDialogOpen(open);
          if (!open) setDeleteUsageAgents([]);
        }}
        title={
          !isCheckingUsage && deleteUsageAgents.length > 0
            ? `Cannot delete ${providerMeta.label}`
            : `Delete ${providerMeta.label} configuration?`
        }
        message={
          <Flex direction="column" gap="2">
            {isCheckingUsage && (
              <Text size="2" style={{ color: 'var(--text-secondary)' }}>
                Checking agent usage…
              </Text>
            )}
            {!isCheckingUsage && deleteUsageAgents.length > 0 && <ProviderInUse agents={deleteUsageAgents} />}
            {!isCheckingUsage && deleteUsageAgents.length === 0 && (
              <Text size="2" style={{ color: 'var(--text-primary)' }}>
                {`This will permanently remove your ${providerMeta.label} API key. ${
                  existingProvider?.isDefault
                    ? 'The next search provider you added will become the default, or DuckDuckGo if there is none.'
                    : 'You can reconfigure it later.'
                }`}
              </Text>
            )}
          </Flex>
        }
        hideConfirm={isCheckingUsage || deleteUsageAgents.length > 0}
        confirmLabel="Delete"
        confirmLoadingLabel="Deleting..."
        confirmVariant="danger"
        isLoading={isDeleting}
        onConfirm={handleDelete}
      />
    </>
  );
}
