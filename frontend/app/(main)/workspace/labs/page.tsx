'use client';

import { LabsSkeleton } from '@/app/(main)/workspace/components/settings-skeletons';
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useRouter } from 'next/navigation';
import {
  Box,
  Flex,
  Text,
  Heading,
  TextField,
  IconButton,
  Select,
  Switch,
  Badge,
  Button,
} from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { Fold } from '@/app/components/ui/fold';
import { BetaBadge } from '@/app/components/ui/beta-badge';
import {
  ConfirmationDialog,
  SettingsSaveBar,
  SettingsSection,
  SettingsRow,
} from '../components';
import { useToastStore } from '@/lib/store/toast-store';
import { describeFailure, isUntoldFailure } from '@/lib/api/error-description';
import { labsChanges, useLabsStore } from './store';
import { RESPONSE_LANGUAGES } from './response-languages';
import { SUPPORTED_LANGUAGES } from '@/lib/i18n/supported-languages';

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

/** Accent-tinted info callout used as a standalone banner */
function InfoCallout({ children }: { children: React.ReactNode }) {
  return (
    <Flex
      align="center"
      gap="3"
      style={{
        backgroundColor: 'var(--accent-a2)',
        border: '1px solid var(--olive-3)',
        borderRadius: 'var(--radius-1)',
        padding: '12px',
      }}
    >
      <IconButton aria-hidden variant="soft" size="1" style={{ flexShrink: 0, cursor: 'default', background: 'var(--slate-a2)' }} tabIndex={-1}>
        <MaterialIcon name="info" size={16} color="var(--accent-11)" />
      </IconButton>
      <Text size="1" style={{ color: 'var(--slate-11)', lineHeight: '16px' }}>
        {children}
      </Text>
    </Flex>
  );
}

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
    <Flex
      align="center"
      justify="between"
      data-testid={`labs-flag-${flag.key}`}
      style={{ width: '100%', gap: 'var(--space-4)' }}
    >
      {/* minWidth 0 and a wrapping title: on a phone the badge and Reset otherwise pushed the switch off-screen. */}
      <Box style={{ flex: 1, minWidth: 0 }}>
        <Flex align="center" gap="2" wrap="wrap">
          <Text
            size="2"
            weight="medium"
            style={{ color: 'var(--slate-12)', display: 'block' }}
          >
            {label}
          </Text>
          {isBetaFlag(flag) ? <BetaBadge /> : null}
          {changed ? (
            <Badge color="amber" variant="soft" size="1" data-testid={`labs-changed-${flag.key}`}>
              {t('workspace.labs.overrides.changed')}
            </Badge>
          ) : null}
          {conflict ? (
            <Badge color="red" variant="soft" size="1" data-testid={`labs-conflict-${flag.key}`}>
              {t('workspace.labs.conflict.badge')}
            </Badge>
          ) : null}
        </Flex>
        {description && (
          <Text
            size="1"
            style={{
              color: 'var(--slate-11)',
              display: 'block',
              marginTop: 2,
              lineHeight: '16px',
              fontWeight: 300,
            }}
          >
            {description}
          </Text>
        )}
        {flag.unavailableReason ? (
          <Text size="1" style={{ color: 'var(--slate-12)', display: 'block', marginTop: 2, lineHeight: '16px' }}>
            {flag.unavailableReason}
          </Text>
        ) : null}
      </Box>
      <Flex align="center" justify="end" gap="3" wrap="wrap" style={{ flexShrink: 0, maxWidth: '50%' }}>
        {changed && onReset ? (
          <Button
            variant="ghost"
            size="1"
            onClick={onReset}
            aria-label={t('workspace.labs.overrides.resetLabel', { flag: label })}
          >
            {t('workspace.labs.overrides.reset', {
              value: flag.defaultEnabled ? t('workspace.labs.overrides.on') : t('workspace.labs.overrides.off'),
            })}
          </Button>
        ) : null}
        <Switch
          checked={checked}
          onCheckedChange={onCheckedChange}
          disabled={!!flag.unavailableReason}
          aria-label={label}
          style={{ cursor: flag.unavailableReason ? 'not-allowed' : 'pointer' }}
          size="1"
        />
      </Flex>
    </Flex>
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
  const [hovered, setHovered] = useState(false);

  return (
    <Flex
      direction="column"
      style={{
        width: '100%',
        border: '1px solid var(--olive-4)',
        borderRadius: 'var(--radius-2)',
        backgroundColor: 'var(--olive-3)',
        overflow: 'hidden',
      }}
    >
      <button
        type="button"
        onClick={() => setOpen((value) => !value)}
        onMouseEnter={() => setHovered(true)}
        onMouseLeave={() => setHovered(false)}
        aria-expanded={open}
        style={{
          appearance: 'none',
          margin: 0,
          padding: '12px 14px',
          border: 'none',
          background: hovered || open ? 'var(--olive-4)' : 'transparent',
          cursor: 'pointer',
          width: '100%',
          textAlign: 'left',
        }}
      >
        <Flex align="center" justify="between" gap="3">
          <Flex align="center" gap="3" style={{ flex: 1, minWidth: 0 }}>
            <Flex
              align="center"
              justify="center"
              style={{
                width: 28,
                height: 28,
                borderRadius: 'var(--radius-2)',
                backgroundColor: 'var(--accent-a3)',
                flexShrink: 0,
              }}
            >
              <MaterialIcon name="tune" size={16} color="var(--accent-11)" />
            </Flex>
            <Flex direction="column" gap="1" style={{ minWidth: 0 }}>
              <Text size="2" weight="medium" style={{ color: 'var(--slate-12)' }}>
                {t('workspace.labs.featureFlags.advancedTitle', 'Show advanced feature flags')}
              </Text>
              <Text size="1" style={{ color: 'var(--slate-11)', fontWeight: 300, lineHeight: '16px' }}>
                {t(
                  'workspace.labs.featureFlags.advancedSubtitle',
                  'Internal flags that most workspaces can leave at their defaults.'
                )}
              </Text>
            </Flex>
          </Flex>
          <MaterialIcon
            name={open ? 'expand_less' : 'expand_more'}
            size={20}
            color="var(--slate-11)"
            style={{ flexShrink: 0 }}
          />
        </Flex>
      </button>
      <Fold open={open}>
        <Flex
          direction="column"
          gap="5"
          style={{
            padding: 14,
            borderTop: '1px solid var(--olive-4)',
            backgroundColor: 'var(--olive-2)',
          }}
        >
          {flags.map(renderRow)}
        </Flex>
      </Fold>
    </Flex>
  );
}

/** Bottom info note (Platform Configuration) */
function PlatformConfigNote() {
  const { t } = useTranslation();
  return (
    <Flex
      align="center"
      gap="3"
      style={{
        backgroundColor: 'var(--accent-a2)',
        border: '1px solid var(--olive-3)',
        borderRadius: 'var(--radius-1)',
        padding: 'var(--space-4)',
      }}
    >
      <IconButton aria-hidden variant="soft" size="1" style={{ flexShrink: 0, cursor: 'default', background: 'var(--slate-a2)' }} tabIndex={-1}>
        <MaterialIcon name="info" size={16} color="var(--accent-11)" />
      </IconButton>
      <Flex direction="column" gap="1">
        <Text size="2" weight="medium" style={{ color: 'var(--slate-12)' }}>
          {t('workspace.labs.title')}
        </Text>
        <Text size="1" style={{ color: 'var(--slate-11)', lineHeight: '16px', fontWeight: 300 }}>
          {t('workspace.labs.subtitle')}
        </Text>
      </Flex>
    </Flex>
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
  const setDefaultLanguage = useLabsStore((s) => s.setDefaultLanguage);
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
            defaultLanguage: settings?.defaultLanguage ?? '',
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
              defaultLanguage: form.defaultLanguage,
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

  if (loadFailed) {
    return (
      <Flex direction="column" align="center" justify="center" gap="3" style={{ height: '100%', width: '100%' }}>
        <Text size="2" role="alert" style={{ color: 'var(--slate-11)' }}>
          {t('workspace.labs.loadError')}
        </Text>
        <Button variant="soft" color="gray" onClick={() => {
          setLoading(true);
          setReloads((n) => n + 1);
        }}>
          {t('action.tryAgain')}
        </Button>
      </Flex>
    );
  }

  return (
    <Box style={{ height: '100%', overflowY: 'auto' }}>
      {/* Page content */}
      <SettingsPageContainer>
        {/* Page header */}
        <Box style={{ marginBottom: 'var(--space-6)' }}>
          <Heading size="5" weight="medium" style={{ color: 'var(--slate-12)' }}>
            {t('workspace.sidebar.nav.labs')}
          </Heading>
          <Text size="2" style={{ color: 'var(--slate-11)', marginTop: 'var(--space-1)', display: 'block' }}>
            {t('workspace.labs.manageSubtitle')}
          </Text>
        </Box>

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
              <Box role="alert" data-testid="labs-conflict" style={{ marginBottom: 'var(--space-5)' }}>
                <InfoCallout>{t('workspace.labs.conflict.message')}</InfoCallout>
              </Box>
            ) : null}

            {/* ── File Upload Limit Section ── */}
            <Box style={{ marginBottom: 'var(--space-5)' }}>
              <Flex direction="column" gap="3">
                <SettingsSection>
                  <Flex align="center" justify="between" style={{ width: '100%' }}>
                    {/* Label + description */}
                    <Box style={{ flex: 1 }}>
                      <Text size="2" weight="medium" style={{ color: 'var(--slate-12)', display: 'block' }}>
                        {t('workspace.labs.fileUploadLimit')}
                      </Text>
                      <Text size="1" style={{ color: 'var(--slate-11)', display: 'block', marginTop: 2, lineHeight: '16px', fontWeight: 300 }}>
                        {t('workspace.labs.fileUploadLimitDescription')}
                      </Text>
                    </Box>
                    {/* Input — fixed 158px, right-aligned */}
                    <Flex direction="column" gap="1" style={{ width: 158, flexShrink: 0 }}>
                      <TextField.Root
                        type="number"
                        placeholder={t('workspace.labs.fileUploadLimitPlaceholder')}
                        value={form.fileSizeLimitMb === '' ? '' : String(form.fileSizeLimitMb)}
                        onChange={handleFileSizeLimitChange}
                        color={errors.fileSizeLimitMb ? 'red' : undefined}
                        min={1}
                        max={MAX_FILE_SIZE_LIMIT_MB}
                      >
                        <TextField.Slot side="right">
                          <Flex
                            align="center"
                            justify="center"
                            style={{
                              backgroundColor: 'var(--accent-a3)',
                              borderRadius: 'var(--radius-1)',
                              padding: '2px 8px',
                              height: 18,
                            }}
                          >
                            <Text size="1" weight="medium" style={{ color: 'var(--accent-a11)' }}>
                              {t('units.mb')}
                            </Text>
                          </Flex>
                        </TextField.Slot>
                      </TextField.Root>
                      {errors.fileSizeLimitMb && (
                        <Text size="1" style={{ color: 'var(--red-a11)' }}>
                          {errors.fileSizeLimitMb}
                        </Text>
                      )}
                    </Flex>
                  </Flex>
                    <InfoCallout>
                  {t('workspace.labs.callout')}
                </InfoCallout>
                </SettingsSection>
              </Flex>
            </Box>

            {/* ── Response Language Section ── */}
            <Box data-testid="labs-response-language" style={{ marginBottom: 'var(--space-5)' }}>
              <SettingsSection>
                <Flex align="center" justify="between" gap="4" style={{ width: '100%' }}>
                  <Box style={{ flex: 1 }}>
                    <Text size="2" weight="medium" style={{ color: 'var(--slate-12)', display: 'block' }}>
                      {t('workspace.labs.responseLanguage.title', 'Response language')}
                    </Text>
                    <Text size="1" style={{ color: 'var(--slate-11)', display: 'block', marginTop: 2, lineHeight: '16px', fontWeight: 300 }}>
                      {t(
                        'workspace.labs.responseLanguage.description',
                        'Chat and the global agent answer in this language. Agents built in Agent Builder keep their own instructions.'
                      )}
                    </Text>
                  </Box>
                  <Select.Root
                    value={form.responseLanguage || NO_LANGUAGE}
                    onValueChange={(value) => setResponseLanguage(value === NO_LANGUAGE ? '' : value)}
                  >
                    <Select.Trigger
                      aria-label={t('workspace.labs.responseLanguage.title', 'Response language')}
                      style={{ width: 220, flexShrink: 0 }}
                    />
                    <Select.Content>
                      <Select.Item value={NO_LANGUAGE}>
                        {t('workspace.labs.responseLanguage.default', 'Match the question (default)')}
                      </Select.Item>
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
                </Flex>
              </SettingsSection>
            </Box>

            {/* ── Default Screen Language Section ── */}
            <Box data-testid="labs-default-language" style={{ marginBottom: 'var(--space-5)' }}>
              <SettingsSection>
                <Flex align="center" justify="between" gap="4" style={{ width: '100%' }}>
                  <Box style={{ flex: 1 }}>
                    <Text size="2" weight="medium" style={{ color: 'var(--slate-12)', display: 'block' }}>
                      {t('workspace.labs.defaultLanguage.title', 'Default screen language')}
                    </Text>
                    <Text size="1" style={{ color: 'var(--slate-11)', display: 'block', marginTop: 2, lineHeight: '16px', fontWeight: 300 }}>
                      {t(
                        'workspace.labs.defaultLanguage.description',
                        "The app's language for people who have not chosen their own. Anyone can still pick another language from their menu."
                      )}
                    </Text>
                  </Box>
                  <Select.Root
                    value={form.defaultLanguage || NO_LANGUAGE}
                    onValueChange={(value) => setDefaultLanguage(value === NO_LANGUAGE ? '' : value)}
                  >
                    <Select.Trigger
                      aria-label={t('workspace.labs.defaultLanguage.title', 'Default screen language')}
                      style={{ width: 220, flexShrink: 0 }}
                    />
                    <Select.Content>
                      <Select.Item value={NO_LANGUAGE}>
                        {t('workspace.labs.defaultLanguage.none', 'Not set (English)')}
                      </Select.Item>
                      {Object.values(SUPPORTED_LANGUAGES).map((language) => (
                        <Select.Item key={language.value} value={language.value}>
                          {language.menuName}
                        </Select.Item>
                      ))}
                    </Select.Content>
                  </Select.Root>
                </Flex>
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
        <PlatformConfigNote />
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
