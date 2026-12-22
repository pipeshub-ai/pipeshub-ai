'use client';

import { PasswordRevealButton } from '@/app/components/ui/password-reveal-button';
import { useTranslation } from 'react-i18next';
import React, { useEffect, useState, useCallback, useRef } from 'react';
import { Flex, Text, Button, TextField, Callout } from '@radix-ui/themes';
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
    <Button
      variant="outline"
      color="gray"
      size="1"
      onClick={() => window.open(providerMeta.docUrl, '_blank')}
      style={{ cursor: 'pointer', gap: 'var(--space-1)' }}
    >
      <span className="material-icons-outlined" style={{ fontSize: 14 }}>
        open_in_new
      </span>
      <Text size="1">{t('workspace.bots.documentation')}</Text>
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
      <MaterialIcon name={providerMeta.icon} size={20} color="var(--slate-12)" />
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
          <Text size="2" style={{ color: 'var(--slate-11)' }}>
            {t(providerMeta.descriptionKey)}
          </Text>

          {provider === 'context' && (
            <Text size="2" style={{ color: 'var(--slate-11)' }}>
              {t('workspace.webSearch.context.fallbackNotice')}
            </Text>
          )}

          <InheritedConfigNotice show={isEdit && inherited} />

          {isEdit && !inherited && (
            <Callout.Root color="blue" size="1" variant="soft">
              <Callout.Icon>
                <MaterialIcon name="info" size={14} color="var(--blue-11)" />
              </Callout.Icon>
              <Callout.Text>
                {existingProvider?.isDefault
                  ? 'This provider is currently set as default. Updating the API key will keep it as default.'
                  : 'Editing an existing configuration. Changes take effect immediately after saving.'}
              </Callout.Text>
            </Callout.Root>
          )}

          {fields.map((field) =>
            field.key === 'apiKey' ? (
              <Flex key={field.key} direction="column" gap="1">
                <Flex align="center" justify="between" gap="3">
                  <Text size="1" weight="medium" style={{ color: 'var(--slate-12)' }}>
                    {provider === 'context' ? t('workspace.webSearch.context.apiKeyLabel') : field.label}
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
                  placeholder={provider === 'context' ? t('workspace.webSearch.context.apiKeyPlaceholder') : field.placeholder}
                  value={apiKey}
                  onChange={(e) => setApiKey(e.target.value)}
                  disabled={isSaving || isDeleting}
                >
                  <TextField.Slot>
                    <MaterialIcon name="key" size={16} color="var(--slate-11)" />
                  </TextField.Slot>
                  <TextField.Slot side="right">
                    <PasswordRevealButton shown={showKey} onToggle={() => setShowKey((v) => !v)} />
                  </TextField.Slot>
                </SecretTextField>
                {field.helperText && (
                  <Text size="1" style={{ color: 'var(--slate-11)' }}>
                    {provider === 'context'
                      ? t('workspace.webSearch.context.apiKeyHelper', { url: 'https://www.context.dev/dashboard/api-keys' })
                      : field.helperText}
                  </Text>
                )}
              </Flex>
            ) : (
              <Flex key={field.key} direction="column" gap="1">
                <Text size="1" weight="medium" style={{ color: 'var(--slate-12)' }}>
                  {field.label}
                </Text>
                <TextField.Root
                  type="url"
                  placeholder={field.placeholder}
                  value={values[field.key] ?? ''}
                  onChange={(e) => setValues((prev) => ({ ...prev, [field.key]: e.target.value }))}
                  disabled={isSaving || isDeleting}
                >
                  <TextField.Slot>
                    <MaterialIcon name="link" size={16} color="var(--slate-11)" />
                  </TextField.Slot>
                </TextField.Root>
                {field.helperText && (
                  <Text size="1" style={{ color: 'var(--slate-11)' }}>
                    {field.helperText}
                  </Text>
                )}
              </Flex>
            ),
          )}

          {errorMessage && (
            <Callout.Root color="red" size="1" variant="soft">
              <Callout.Icon>
                <MaterialIcon name="error" size={14} color="var(--red-11)" />
              </Callout.Icon>
              <Callout.Text>{errorMessage}</Callout.Text>
            </Callout.Root>
          )}

          {isEdit && (
            <Flex
              direction="column"
              gap="2"
              style={{
                marginTop: 8,
                padding: '12px',
                borderRadius: 'var(--radius-2)',
                border: '1px solid var(--red-5)',
                backgroundColor: 'var(--red-2)',
              }}
            >
              <Text size="1" weight="medium" style={{ color: 'var(--slate-12)' }}>
                Danger zone
              </Text>
              <Text size="1" style={{ color: 'var(--slate-11)', fontWeight: 300 }}>
                Remove this provider&apos;s configuration. If it is the default, the next search
                provider you added becomes the default, or DuckDuckGo if there is none.
              </Text>
              <Flex>
                <Button
                  variant="outline"
                  color="red"
                  size="1"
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
                  style={{
                    cursor: isSaving || isDeleting ? 'not-allowed' : 'pointer',
                    gap: 4,
                  }}
                >
                  <MaterialIcon name="delete" size={14} color="var(--red-11)" />
                  Delete provider
                </Button>
              </Flex>
            </Flex>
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
              <Text size="2" style={{ color: 'var(--slate-11)', fontStyle: 'italic' }}>
                Checking agent usage…
              </Text>
            )}
            {!isCheckingUsage && deleteUsageAgents.length > 0 && (
              <Flex
                direction="column"
                gap="1"
                style={{
                  padding: '10px 12px',
                  borderRadius: 'var(--radius-2)',
                  border: '1px solid var(--red-5)',
                  backgroundColor: 'var(--red-2)',
                }}
              >
                <Text size="1" weight="medium" style={{ color: 'var(--red-11)' }}>
                  This provider is currently used by {deleteUsageAgents.length}{' '}
                  {deleteUsageAgents.length === 1 ? 'agent' : 'agents'}:
                </Text>
                <Flex direction="column" gap="1" style={{ paddingLeft: 4 }}>
                  {deleteUsageAgents.map((agent) => (
                    <Text key={agent._key} size="1" style={{ color: 'var(--slate-12)' }}>
                      • <Text weight="medium" size="1">{agent.name}</Text>
                      {agent.creatorName && (
                        <Text size="1" style={{ color: 'var(--slate-11)' }}>
                          {' '}(created by {agent.creatorName})
                        </Text>
                      )}
                    </Text>
                  ))}
                </Flex>
                <Text size="1" style={{ color: 'var(--red-11)', marginTop: 2 }}>
                  Please remove the web search configuration from these agents before deleting this provider.
                </Text>
              </Flex>
            )}
            {!isCheckingUsage && deleteUsageAgents.length === 0 && (
              <Text size="2" style={{ color: 'var(--slate-12)', lineHeight: '20px' }}>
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
