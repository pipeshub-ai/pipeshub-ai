'use client';

import { LabsSkeleton } from '@/app/(main)/workspace/components/settings-skeletons';
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useRouter } from 'next/navigation';
import { Box, Flex, Select, Text, TextField } from '@radix-ui/themes';
import { IconTile } from '@/app/components/ui/icon-tile';
import { Badge } from '@/app/components/ui/badge';
import { Button } from '@/app/components/ui/button';
import { Card } from '@/app/components/ui/card';
import { Notice } from '@/app/components/ui/notice';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { Fold } from '@/app/components/ui/fold';
import { BetaBadge } from '@/app/components/ui/beta-badge';
import {
  ConfirmationDialog,
  SettingsPageHeader,
  SettingsRow,
  SettingsRowTextField,
  SettingsSaveBar,
  SettingsSection,
  SwitchRow,
} from '../components';
import { LoadFailed } from '../components/load-failed';
import { useToastStore } from '@/lib/store/toast-store';
import { describeFailure, isUntoldFailure } from '@/lib/api/error-description';
import { labsChanges, useLabsStore } from './store';
import { RESPONSE_LANGUAGES } from './response-languages';

// Radix Select items cannot have an empty value, so "no language set" travels as this.
const NO_LANGUAGE = '__none__';
import { LabsApi, MAX_FILE_SIZE_LIMIT_MB, bytesToMb, isLabsChanged, mbToBytes, type AvailableFlag } from './api';
import { isBetaFlag } from './beta';
import { LABS_SETTINGS_CHANGED } from '../components/durable-default-notice';
import { useUserStore, selectIsAdmin, selectIsProfileInitialized } from '@/lib/store/user-store';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { VectorStoreActions } from '../connectors/components/vector-store-actions';
import { SettingsPageContainer } from '@/app/(main)/workspace/components/settings-page-container';
import { StoredSettingsBanner, StoredSettingsReplacingNote } from '@/app/components/stored-settings-banner';
import { claimStoredSettingsError, type StoredSettingsErrorKind } from '@/lib/api/stored-settings-error';
import { LabsExtras } from '@/config';

// ========================================
// Local Sub-components
// ========================================

function FeatureFlagRow({
  flag,
  checked,
  onCheckedChange,
  changed = false,
  conflict = false,
  onReset,
}: {
  flag: AvailableFlag;
  checked: boolean;
  onCheckedChange: (value: boolean) => void;
  /** An admin's override differs from the default: show it and offer the reset. */
  changed?: boolean;
  /** Someone else saved this flag since the page loaded. */
  conflict?: boolean;
  onReset?: () => void;
}) {
  const { t } = useTranslation();
  const label = flag.label || flag.key;
  const description = flag.descriptionKey
    ? t(flag.descriptionKey, { defaultValue: flag.description, description: flag.description })
    : flag.description;
  return (
    <Box data-testid={`labs-flag-${flag.key}`}>
      <SwitchRow
        label={label}
        badge={
          <>
            {isBetaFlag(flag) ? <BetaBadge /> : null}
            {changed ? (
              <Badge tone="warning" data-testid={`labs-changed-${flag.key}`}>
                {t('workspace.labs.overrides.changed')}
              </Badge>
            ) : null}
            {conflict ? (
              <Badge tone="danger" data-testid={`labs-conflict-${flag.key}`}>
                {t('workspace.labs.conflict.badge')}
              </Badge>
            ) : null}
          </>
        }
        description={
          (description || flag.unavailableReason) && (
            <>
              {description}
              {flag.unavailableReason ? (
                <Text as="div" size="1" style={{ color: 'var(--text-primary)' }}>
                  {flag.unavailableReason}
                </Text>
              ) : null}
            </>
          )
        }
        actions={
          changed && onReset ? (
            <Button
              intent="link"
              size="sm"
              onClick={onReset}
              aria-label={t('workspace.labs.overrides.resetLabel', { flag: label })}
            >
              {t('workspace.labs.overrides.reset', {
                value: flag.defaultEnabled ? t('workspace.labs.overrides.on') : t('workspace.labs.overrides.off'),
              })}
            </Button>
          ) : null
        }
        checked={checked}
        disabled={!!flag.unavailableReason}
        onChange={onCheckedChange}
      />
    </Box>
  );
}

function AdvancedFlagsAccordion({
  flags,
  renderRow,
}: {
  flags: AvailableFlag[];
  renderRow: (flag: AvailableFlag) => React.ReactNode;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);

  return (
    <Card padding="none" style={{ overflow: 'hidden' }}>
      <button
        type="button"
        className="hover-row"
        onClick={() => setOpen((value) => !value)}
        aria-expanded={open}
        style={{
          display: 'flex',
          alignItems: 'center',
          gap: 'var(--space-3)',
          width: '100%',
          padding: 'var(--space-3)',
          border: 'none',
          font: 'inherit',
          textAlign: 'left',
        }}
      >
        <IconTile icon="tune" />
        <Flex direction="column" gap="1" flexGrow="1" minWidth="0">
          <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
            {t('workspace.labs.featureFlags.advancedTitle')}
          </Text>
          <Text size="1" style={{ color: 'var(--text-secondary)' }}>
            {t('workspace.labs.featureFlags.advancedSubtitle')}
          </Text>
        </Flex>
        <MaterialIcon
          name="expand_more"
          size={20}
          color="var(--text-secondary)"
          style={{
            flexShrink: 0,
            transform: open ? 'rotate(180deg)' : undefined,
            transition: 'transform var(--motion-control) var(--motion-ease)',
          }}
        />
      </button>
      <Fold open={open}>
        <Flex direction="column" gap="5" p="3" style={{ borderTop: '1px solid var(--border-subtle)' }}>
          {flags.map(renderRow)}
        </Flex>
      </Fold>
    </Card>
  );
}

// ========================================
// Main Page
// ========================================

export default function LabsPage() {
  const { t } = useTranslation();
  const router = useRouter();
  const addToast = useToastStore((s) => s.addToast);
  const isAdmin = useUserStore(selectIsAdmin);
  const isProfileInitialized = useUserStore(selectIsProfileInitialized);
  const refreshGlobalFlags = useFeatureFlagsStore((s) => s.fetchFlags);

  // ── Store selectors (must run every render; see Rules of Hooks) ──
  const form = useLabsStore((s) => s.form);
  const savedForm = useLabsStore((s) => s.savedForm);
  const availableFlags = useLabsStore((s) => s.availableFlags);
  const errors = useLabsStore((s) => s.errors);
  const discardDialogOpen = useLabsStore((s) => s.discardDialogOpen);
  const isLoading = useLabsStore((s) => s.isLoading);

  const setFileSizeLimitMb = useLabsStore((s) => s.setFileSizeLimitMb);
  const setFlagValue = useLabsStore((s) => s.setFlagValue);
  const setResponseLanguage = useLabsStore((s) => s.setResponseLanguage);
  const resetFlag = useLabsStore((s) => s.resetFlag);
  const overrides = useLabsStore((s) => s.overrides);
  const setForm = useLabsStore((s) => s.setForm);
  const markSaved = useLabsStore((s) => s.markSaved);
  const setErrors = useLabsStore((s) => s.setErrors);
  const discardChanges = useLabsStore((s) => s.discardChanges);
  const setDiscardDialogOpen = useLabsStore((s) => s.setDiscardDialogOpen);
  const setLoading = useLabsStore((s) => s.setLoading);
  const isDirty = useLabsStore((s) => s.isDirty);
  // Settings that cannot be read are one note; the admin's way out is to save the form again as a replacement.
  const [settingsError, setSettingsError] = useState<StoredSettingsErrorKind | null>(null);
  const [replacing, setReplacing] = useState(false);
  const conflicts = useLabsStore((s) => s.conflicts);
  const savedFileUploadBytes = useLabsStore((s) => s.savedFileUploadBytes);
  const rebaseOnServer = useLabsStore((s) => s.rebaseOnServer);
  const regularFlags = availableFlags.filter((flag) => !flag.advanced);
  const advancedFlags = availableFlags.filter((flag) => !!flag.advanced);
  const renderFlagRow = (flag: AvailableFlag) => (
    <FeatureFlagRow
      key={flag.key}
      flag={flag}
      checked={!flag.unavailableReason && !!form.featureFlags[flag.key]}
      onCheckedChange={(val) => setFlagValue(flag.key, val)}
      changed={!flag.unavailableReason && flag.key in overrides && !form.resets.includes(flag.key)}
      conflict={conflicts.includes(flag.key)}
      onReset={() => resetFlag(flag.key)}
    />
  );

  useEffect(() => {
    if (isProfileInitialized && isAdmin === false) {
      router.replace('/workspace/general');
    }
  }, [isProfileInitialized, isAdmin, router]);

  // ── Load config on mount, and again when the durable-chat notice changes it ──
  const [reloads, setReloads] = React.useState(0);
  useEffect(() => {
    const reload = () => setReloads((n) => n + 1);
    window.addEventListener(LABS_SETTINGS_CHANGED, reload);
    return () => window.removeEventListener(LABS_SETTINGS_CHANGED, reload);
  }, []);
  // A failed read must not look like an empty or finished form.
  const [loadFailed, setLoadFailed] = useState(false);
  // The store outlives the page: don't offer an earlier visit's form while the first load is pending.
  useEffect(() => {
    setLoading(true);
  }, [setLoading]);

  useEffect(() => {
    if (!isProfileInitialized || isAdmin === false) {
      return;
    }
    let cancelled = false;
    const fetchConfig = async () => {
      try {
        const settingsRead = LabsApi.getSettings();
        // Claimed as it fails, so the note below is the only place that says so.
        settingsRead.catch(claimStoredSettingsError);
        const [settingsResult, flagsResult] = await Promise.allSettled([
          settingsRead,
          LabsApi.getAvailableFlags(),
        ]);
        if (cancelled) return;
        // Settings that cannot be read are shown in place, with their recovery; any other failure is the page's load error.
        const storedError =
          settingsResult.status === 'rejected' ? claimStoredSettingsError(settingsResult.reason) : null;
        if (settingsResult.status === 'rejected' && !storedError) throw settingsResult.reason;
        if (flagsResult.status === 'rejected') throw flagsResult.reason;
        setSettingsError(storedError);
        const settings = settingsResult.status === 'fulfilled' ? settingsResult.value : null;
        const flags = flagsResult.value;
        setLoadFailed(false);

        // Merge server-provided flag values with descriptor defaults so every
        // available flag has an effective boolean value in the form.
        const serverFlags = settings?.featureFlags ?? {};
        const featureFlags: Record<string, boolean> = {};
        for (const def of flags) {
          featureFlags[def.key] =
            typeof serverFlags[def.key] === 'boolean'
              ? serverFlags[def.key]
              : !!def.defaultEnabled;
        }

        setForm(
          {
            fileSizeLimitMb: settings ? bytesToMb(settings.fileUploadMaxSizeBytes) : '',
            featureFlags,
            resets: [],
            responseLanguage: settings?.responseLanguage ?? '',
          },
          flags,
          settings?.featureFlagOverrides ?? {},
          settings?.fileUploadMaxSizeBytes ?? null,
        );
      } catch {
        if (cancelled) return;
        setLoadFailed(true);
        setLoading(false);
      }
    };
    fetchConfig();
    return () => {
      cancelled = true;
    };
  }, [isProfileInitialized, isAdmin, setForm, setLoading, reloads]);

  // ── Validation ─────────────────────────────────────────────
  const validate = useCallback((): boolean => {
    const newErrors: { fileSizeLimitMb?: string } = {};
    const limit = form.fileSizeLimitMb;
    if (!replacing && limit === savedForm.fileSizeLimitMb) {
      // Not part of this save, so a stored limit this form would refuse cannot block the other settings.
    } else if (limit === '' || limit === undefined) {
      newErrors.fileSizeLimitMb = t('workspace.labs.errors.fileSizeRequired');
    } else if (!Number.isInteger(limit)) {
      newErrors.fileSizeLimitMb = t('workspace.labs.errors.fileSizeWhole');
    } else if (limit > MAX_FILE_SIZE_LIMIT_MB) {
      newErrors.fileSizeLimitMb = t('workspace.labs.errors.fileSizeMax');
    } else if (limit <= 0) {
      newErrors.fileSizeLimitMb = t('workspace.labs.errors.fileSizeMin');
    }
    setErrors(newErrors);
    return Object.keys(newErrors).length === 0;
  }, [form.fileSizeLimitMb, savedForm.fileSizeLimitMb, replacing, setErrors, t]);

  // ── Save ───────────────────────────────────────────────────
  const handleSaveRef = useRef<() => Promise<void>>(async () => {});

  const handleSave = useCallback(async () => {
    if (!validate()) return;

    try {
      // Only what the admin changed: a flag nobody touched keeps following its release default (UX1). A replacement has
      // no stored settings to keep, so it sends every setting the form shows.
      const warnings = await LabsApi.saveSettings(
        replacing
          ? {
              fileUploadMaxSizeBytes: mbToBytes(Number(form.fileSizeLimitMb)),
              featureFlags: form.featureFlags,
              responseLanguage: form.responseLanguage,
            }
          : labsChanges(form, savedForm, availableFlags, savedFileUploadBytes),
        replacing,
      );

      markSaved();
      setSettingsError(null);
      setReplacing(false);
      refreshGlobalFlags();

      addToast({ variant: 'success', title: t('workspace.labs.toasts.saveSuccess') });
      // Last, so it replaces the success toast (one shows at a time), and as one toast so no warning replaces another.
      if (warnings?.length > 0) {
        addToast({
          variant: 'warning',
          title: t('workspace.labs.toasts.saveWarning'),
          description: warnings.map((warning) => warning.message).join(' '),
        });
      }

    } catch (error) {
      if (isLabsChanged(error)) {
        // UX2: another admin saved first. Show what is stored now, keep this admin's edits, and let them decide again.
        try {
          rebaseOnServer(await LabsApi.getSettings());
          return;
        } catch {
          // Falls through to the generic failure below.
        }
      }
      if (isUntoldFailure(error)) return;
      // A quiet call: the server's reason and reference show here, with Try again.
      addToast({
        variant: 'error',
        title: t('workspace.labs.toasts.saveError'),
        description: describeFailure(error, t('errorToast.somethingWentWrongDescription')),
        action: {
          label: t('message.tryAgain'),
          onClick: () => handleSaveRef.current(),
        },
      });
    }
  }, [form, savedForm, availableFlags, savedFileUploadBytes, validate, markSaved, refreshGlobalFlags, addToast, rebaseOnServer, replacing]);

  handleSaveRef.current = handleSave;

  // ── Discard ────────────────────────────────────────────────
  const handleDiscard = useCallback(() => {
    setDiscardDialogOpen(true);
  }, [setDiscardDialogOpen]);

  const handleDiscardConfirm = useCallback(() => {
    discardChanges();
    addToast({
      variant: 'success',
      title: t('workspace.labs.toasts.discardSuccess'),
      description: t('workspace.labs.toasts.discardSuccessDescription'),
    });
  }, [discardChanges, addToast]);

  // No UI (and no fetch — see effect guard) until profile is known and user is not a confirmed non-admin.
  if (!isProfileInitialized || isAdmin === false) {
    return null;
  }

  // ── File size limit input handler ──────────────────────────
  const handleFileSizeLimitChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const raw = e.target.value;
    if (raw === '') {
      setFileSizeLimitMb('');
      return;
    }
    // Number, not parseInt: 1.7 is refused on save instead of being stored as 1.
    const num = Number(raw);
    if (!isNaN(num)) {
      setFileSizeLimitMb(num);
    }
  };

  // ── Loading state ──────────────────────────────────────────
  if (isLoading) {
    return (
      <LabsSkeleton />
    );
  }

  const header = (
    <SettingsPageHeader title={t('workspace.sidebar.nav.labs')} subtitle={t('workspace.labs.manageSubtitle')} />
  );

  if (loadFailed) {
    return (
      <Box style={{ height: '100%', overflowY: 'auto' }}>
        <SettingsPageContainer>
          {header}
          <LoadFailed
            title={t('workspace.labs.loadError')}
            onRetry={() => {
              setLoading(true);
              setReloads((n) => n + 1);
            }}
          />
        </SettingsPageContainer>
      </Box>
    );
  }

  return (
    <Box style={{ height: '100%', overflowY: 'auto' }}>
      {/* Page content */}
      <SettingsPageContainer>
        {header}

        {settingsError && !replacing && (
          <Box style={{ marginBottom: 'var(--space-5)' }}>
            <StoredSettingsBanner
              kind={settingsError}
              onReplace={() => setReplacing(true)}
              actionHintKey="storedSettings.replaceHintNoSecrets"
            />
          </Box>
        )}
        {replacing && (
          <Box style={{ marginBottom: 'var(--space-5)' }}>
            <StoredSettingsReplacingNote messageKey="storedSettings.replacingNoSecrets" />
          </Box>
        )}

        {/* Nothing to show or save while the settings cannot be read, until the admin chooses to replace them. */}
        {(settingsError !== 'unreadable' || replacing) && (
          <>
            {conflicts.length > 0 ? (
              <Notice tone="warning" role="alert" data-testid="labs-conflict" mb="5">
                {t('workspace.labs.conflict.message')}
              </Notice>
            ) : null}

            {/* ── File Upload Limit Section ── */}
            <Box style={{ marginBottom: 'var(--space-5)' }}>
              <SettingsSection>
                <SettingsRow
                  label={t('workspace.labs.fileUploadLimit')}
                  description={t('workspace.labs.fileUploadLimitDescription')}
                >
                  <Flex direction="column" gap="1">
                    <SettingsRowTextField
                      type="number"
                      placeholder={t('workspace.labs.fileUploadLimitPlaceholder')}
                      value={form.fileSizeLimitMb === '' ? '' : String(form.fileSizeLimitMb)}
                      onChange={handleFileSizeLimitChange}
                      color={errors.fileSizeLimitMb ? 'red' : undefined}
                      min={1}
                      max={MAX_FILE_SIZE_LIMIT_MB}
                    >
                      <TextField.Slot side="right">
                        <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                          {t('units.mb')}
                        </Text>
                      </TextField.Slot>
                    </SettingsRowTextField>
                    {errors.fileSizeLimitMb && (
                      <Text size="1" role="alert" style={{ color: 'var(--red-11)' }}>
                        {errors.fileSizeLimitMb}
                      </Text>
                    )}
                  </Flex>
                </SettingsRow>
                <Notice>{t('workspace.labs.callout')}</Notice>
              </SettingsSection>
            </Box>

            {/* ── Response Language Section ── */}
            <Box data-testid="labs-response-language" style={{ marginBottom: 'var(--space-5)' }}>
              <SettingsSection>
                <SettingsRow
                  label={t('workspace.labs.responseLanguage.title')}
                  description={t('workspace.labs.responseLanguage.description')}
                >
                  <Select.Root
                    value={form.responseLanguage || NO_LANGUAGE}
                    onValueChange={(value) => setResponseLanguage(value === NO_LANGUAGE ? '' : value)}
                  >
                    <Select.Trigger
                      aria-label={t('workspace.labs.responseLanguage.title')}
                      style={{ width: '100%' }}
                    />
                    <Select.Content>
                      <Select.Item value={NO_LANGUAGE}>{t('workspace.labs.responseLanguage.default')}</Select.Item>
                      {form.responseLanguage &&
                        !RESPONSE_LANGUAGES.some((language) => language.value === form.responseLanguage) && (
                          <Select.Item value={form.responseLanguage}>{form.responseLanguage}</Select.Item>
                        )}
                      {RESPONSE_LANGUAGES.map((language) => (
                        <Select.Item key={language.value} value={language.value}>
                          {language.label}
                        </Select.Item>
                      ))}
                    </Select.Content>
                  </Select.Root>
                </SettingsRow>
              </SettingsSection>
            </Box>

            {/* ── Feature Flags Section ── */}
            {availableFlags.length > 0 && (
              <Box data-testid="labs-flags-section" style={{ marginBottom: 'var(--space-5)' }}>
                <SettingsSection
                  title={t('workspace.labs.featureFlags.title', 'Feature flags')}
                  description={t(
                    'workspace.labs.featureFlags.subtitle',
                    'Toggle experimental capabilities for every agent in this workspace.'
                  )}
                >
                  {regularFlags.map(renderFlagRow)}
                  {advancedFlags.length > 0 && <AdvancedFlagsAccordion flags={advancedFlags} renderRow={renderFlagRow} />}
                </SettingsSection>
              </Box>
            )}

            {/* ── Sections an edition adds after the feature flags ── */}
            <LabsExtras />

            {/* ── Vector Store Section ── */}
            {savedForm.featureFlags.ENABLE_VECTOR_STORE_REBUILD === true && (
              <Box style={{ marginBottom: 'var(--space-5)' }}>
                <SettingsSection
                  title={t('workspace.labs.vectorStore.title', 'Vector Store')}
                  description={t(
                    'workspace.labs.vectorStore.subtitle',
                    'Delete all embeddings or re-embed every record from stored content.'
                  )}
                >
                  <VectorStoreActions />
                </SettingsSection>
              </Box>
            )}
          </>
        )}

        {/* ── Platform Configuration note ── */}
        <Notice title={t('workspace.labs.title')}>{t('workspace.labs.subtitle')}</Notice>
      </SettingsPageContainer>

      {/* ── Discard Confirmation Dialog ── */}
      <ConfirmationDialog
        open={discardDialogOpen}
        onOpenChange={setDiscardDialogOpen}
        title={t('workspace.labs.discardDialog.title')}
        message={t('workspace.labs.discardDialog.message')}
        confirmLabel={t('workspace.labs.discardDialog.confirm')}
        cancelLabel={t('workspace.labs.discardDialog.cancel')}
        confirmVariant="danger"
        onConfirm={handleDiscardConfirm}
      />

      {/* ── Settings Save Bar (shown when dirty) ── */}
      <SettingsSaveBar visible={isDirty()} onDiscard={handleDiscard} onSave={handleSave} />
    </Box>
  );
}
