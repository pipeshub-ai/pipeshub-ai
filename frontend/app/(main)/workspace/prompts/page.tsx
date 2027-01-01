'use client';

import { PromptsSkeleton } from '@/app/(main)/workspace/components/settings-skeletons';
import React, { useCallback, useEffect, useState } from 'react';
import { Trans, useTranslation } from 'react-i18next';
import { useRouter } from 'next/navigation';
import {
  Box,
  Button,
  Flex,
  Heading,
  IconButton,
  Text,
  TextArea,
} from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { SettingsSaveBar } from '../components';
import { toast, useToastStore } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { claimStoredSettingsError } from '@/lib/api/stored-settings-error';
import { useUserStore, selectIsAdmin, selectIsProfileInitialized } from '@/lib/store/user-store';
import { ServiceGate } from '@/app/components/ui/service-gate';
import { PromptsApi } from './api';
import { SettingsPageContainer } from '@/app/(main)/workspace/components/settings-page-container';

// ============================================================
// Sub-components
// ============================================================

interface PromptSectionCardProps {
  iconName: string;
  title: string;
  description: string;
  children: React.ReactNode;
  action?: React.ReactNode;
  testId?: string;
}

function PromptSectionCard({
  iconName,
  title,
  description,
  children,
  action,
  testId,
}: PromptSectionCardProps) {
  return (
    <Flex
      direction="column"
      data-testid={testId}
      style={{
        border: '1px solid var(--olive-3)',
        borderRadius: 'var(--radius-1)',
        overflow: 'hidden',
        backgroundColor: 'var(--olive-2)',
        backdropFilter: 'var(--frost-filter)',
      }}
    >
      {/* Card header row */}
      <Flex
        align="center"
        justify="between"
        gap="3"
        style={{ padding: 'var(--space-3) var(--space-4)' }}
      >
        <Flex
          align="center"
          justify="center"
          style={{
            width: 36,
            height: 36,
            borderRadius: 'var(--radius-1)',
            backgroundColor: 'var(--accent-2)',
            flexShrink: 0,
          }}
        >
          <MaterialIcon name={iconName} size={20} color="var(--accent-11)" />
        </Flex>
        <Flex direction="column" gap="1" style={{ flex: 1 }}>
          <Text size="2" weight="medium" style={{ color: 'var(--slate-12)' }}>
            {title}
          </Text>
          <Text size="1" style={{ color: 'var(--slate-11)', fontWeight: 300, lineHeight: '16px' }}>
            {description}
          </Text>
        </Flex>
        {action}
      </Flex>

      {/* Divider */}
          <Box px="4">
            <Box style={{ height: 1, background: 'var(--olive-3)' }} />
          </Box>
      {/* Content */}
      <Flex direction="column" gap="3" style={{ padding: 'var(--space-4)' }}>
        {children}
      </Flex>
    </Flex>
  );
}

interface PromptEditorProps {
  label: string;
  value: string;
  placeholder: string;
  helperText: string;
  onChange: (value: string) => void;
  onClear: () => void;
}

function ResetToDefaultButton({ disabled, onClick }: { disabled: boolean; onClick: () => void }) {
  const { t } = useTranslation();
  return (
    <Button variant="soft" color="gray" size="2" disabled={disabled} onClick={onClick} style={{ flexShrink: 0 }}>
      {t('workspace.prompts.resetToDefault')}
    </Button>
  );
}

function PromptEditor({
  label,
  value,
  placeholder,
  helperText,
  onChange,
  onClear,
}: PromptEditorProps) {
  return (
    <>
      {/* With a label the reset sits beside it; without one the card header carries it (`ResetToDefaultButton`). */}
      {label ? (
        <Flex align="center" justify="between">
          <Text size="2" weight="medium" style={{ color: 'var(--slate-12)' }}>
            {label}
          </Text>
          <ResetToDefaultButton disabled={!value} onClick={onClear} />
        </Flex>
      ) : null}

      <TextArea
        rows={6}
        placeholder={placeholder}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        style={{ resize: 'vertical' }}
      />

      <Text size="1" style={{ color: 'var(--slate-11)', lineHeight: '16px', fontWeight: 300 }}>
        {helperText}
      </Text>
    </>
  );
}

function PromptConfigCallout() {
  const { t } = useTranslation();
  return (
    <Flex
      align="center"
      gap="3"
      style={{
        background: 'var(--accent-a2)',
        padding: 'var(--space-3) var(--space-4)',
      }}
    >
       <IconButton aria-hidden variant="soft" size="2" style={{ flexShrink: 0, cursor: 'default', background: 'var(--slate-a2)' }} tabIndex={-1}>
        <MaterialIcon name="info" size={16} color="var(--accent-11)" />
      </IconButton>
      <Flex direction="column" gap="1">
        <Text size="2" weight="medium" style={{ color: 'var(--slate-12)' }}>
          {t('workspace.prompts.configCalloutTitle')}
        </Text>
        <Text size="1" style={{ color: 'var(--slate-11)', lineHeight: '16px', fontWeight: 300 }}>
          {t('workspace.prompts.configCalloutDescription')}
        </Text>
      </Flex>
    </Flex>
  );
}

// ============================================================
// Main Page
// ============================================================

export default function PromptsPage() {
  const { t } = useTranslation();
  const addToast = useToastStore((s) => s.addToast);
  const router = useRouter();
  const isAdmin = useUserStore(selectIsAdmin);
  const isProfileInitialized = useUserStore(selectIsProfileInitialized);

  const [isLoading, setIsLoading] = useState(true);
  const [loadError, setLoadError] = useState(false);
  const [isSaving, setIsSaving] = useState(false);

  // Current editor state
  const [customPrompt, setCustomPrompt] = useState('');
  const [customPromptWebSearch, setCustomPromptWebSearch] = useState('');
  const [customPromptAgent, setCustomPromptAgent] = useState('');

  // Saved snapshot for dirty-state detection
  const [savedPrompt, setSavedPrompt] = useState('');
  const [savedPromptWebSearch, setSavedPromptWebSearch] = useState('');
  const [savedPromptAgent, setSavedPromptAgent] = useState('');

  const isDirty =
    customPrompt !== savedPrompt ||
    customPromptWebSearch !== savedPromptWebSearch ||
    customPromptAgent !== savedPromptAgent;

  // The sidebar hides this page from members, but the URL still opens it. A profile that failed
  // to load leaves isAdmin null; General is open to everyone, so that goes there too.
  useEffect(() => {
    if (isProfileInitialized && isAdmin !== true) {
      router.replace('/workspace/general');
    }
  }, [isProfileInitialized, isAdmin, router]);

  // ── Load on mount ──────────────────────────────────────────
  const load = useCallback(async () => {
    setLoadError(false);
    setIsLoading(true);
    try {
      const prompts = await PromptsApi.getSystemPrompts();
      setCustomPrompt(prompts.customSystemPrompt);
      setCustomPromptWebSearch(prompts.customSystemPromptWebSearch);
      setCustomPromptAgent(prompts.customSystemPromptAgent);
      setSavedPrompt(prompts.customSystemPrompt);
      setSavedPromptWebSearch(prompts.customSystemPromptWebSearch);
      setSavedPromptAgent(prompts.customSystemPromptAgent);
    } catch {
      // Editors stay hidden so a save cannot overwrite prompts that were never read.
      setLoadError(true);
    } finally {
      setIsLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!isProfileInitialized || isAdmin !== true) return;
    void load();
  }, [isProfileInitialized, isAdmin, load]);

  // ── Handlers ───────────────────────────────────────────────
  // "Reset to Default" means removing the org override entirely — an empty
  // custom instructions field, not a hardcoded placeholder string. The
  // backend already treats a blank/missing value as "no custom instructions
  // section" (see `PipesHubPromptBuilder`), so clearing here IS the default.
  const handleUseDefaultInternal = useCallback(() => {
    setCustomPrompt('');
  }, []);

  const handleUseDefaultWebSearch = useCallback(() => {
    setCustomPromptWebSearch('');
  }, []);

  const handleUseDefaultAgent = useCallback(() => {
    setCustomPromptAgent('');
  }, []);

  const handleSave = useCallback(async () => {
    setIsSaving(true);
    try {
      await PromptsApi.saveSystemPrompts({
        customSystemPrompt: customPrompt,
        customSystemPromptWebSearch: customPromptWebSearch,
        customSystemPromptAgent: customPromptAgent,
      });
      setSavedPrompt(customPrompt);
      setSavedPromptWebSearch(customPromptWebSearch);
      setSavedPromptAgent(customPromptAgent);
      addToast({
        variant: 'success',
        title: t('workspace.prompts.toasts.saved'),
        description: t('workspace.prompts.toasts.savedDescription'),
      });
    } catch (err: unknown) {
      // The API client shows a stored-settings error a tick later: claimed, so it does not follow the toast below.
      claimStoredSettingsError(err);
      // One toast: the API client's, with the server's reason and reference, takes our title and Try again. The call is
      // not made quiet, because a quiet 4xx is left out of the recent errors kept for support.
      const toastId = toastApiFailure(err, t('workspace.prompts.toasts.saveError'));
      if (toastId) toast.update(toastId, { action: { label: t('action.tryAgain'), onClick: handleSave } });
    } finally {
      setIsSaving(false);
    }
  }, [customPrompt, customPromptWebSearch, customPromptAgent, addToast, t]);

  const handleDiscard = useCallback(() => {
    setCustomPrompt(savedPrompt);
    setCustomPromptWebSearch(savedPromptWebSearch);
    setCustomPromptAgent(savedPromptAgent);
    addToast({
      variant: 'success',
      title: t('workspace.prompts.toasts.discarded'),
      description: t('workspace.prompts.toasts.discardedDescription'),
    });
  }, [savedPrompt, savedPromptWebSearch, savedPromptAgent, addToast, t]);

  if (!isProfileInitialized || isAdmin !== true) {
    return null;
  }

  // ── Loading state ──────────────────────────────────────────
  if (isLoading) {
    return (
      <PromptsSkeleton />
    );
  }

  if (loadError) {
    return (
      <Flex direction="column" align="center" justify="center" gap="3" style={{ height: '100%', width: '100%' }}>
        <Text size="2" style={{ color: 'var(--slate-11)' }}>
          {t('workspace.prompts.loadError.title')}
        </Text>
        <Button variant="soft" color="gray" size="2" onClick={() => void load()}>
          {t('action.tryAgain')}
        </Button>
      </Flex>
    );
  }

  return (
    <ServiceGate services={['query']}>
    <Box style={{ height: '100%', overflowY: 'auto' }}>
      <SettingsPageContainer>

        {/* ── Page Header ── */}
        <Flex align="start" justify="between" wrap="wrap" gap="3" style={{ marginBottom: 'var(--space-6)' }}>
          <Box style={{ flex: '1 1 240px', minWidth: 0 }}>
            <Heading size="5" weight="medium" style={{ color: 'var(--slate-12)' }}>
              {t('workspace.prompts.customInstructionsTitle')}
            </Heading>
            <Text size="2" style={{ color: 'var(--slate-11)', marginTop: 4, display: 'block' }}>
              {t('workspace.prompts.customInstructionsDescription')}
            </Text>
          </Box>
          <Button
            variant="outline"
            color="gray"
            size="2"
            onClick={() =>
              window.open('https://docs.pipeshub.com/workspace/prompts', '_blank')
            }
          >
            <MaterialIcon name="open_in_new" size={14} />
            {t('workspace.bots.documentation')}
          </Button>
        </Flex>

        {/* ── Scope Callout: Chat Assistant only, not Agent Builder ── */}
        <Flex
          align="center"
          gap="3"
          style={{
            background: 'var(--slate-a2)',
            padding: 'var(--space-3) var(--space-4)',
            marginBottom: 20,
            borderRadius: 'var(--radius-1)',
          }}
        >
          <IconButton aria-hidden variant="soft" size="2" style={{ flexShrink: 0, cursor: 'default', background: 'var(--slate-a3)' }} tabIndex={-1}>
            <MaterialIcon name="info" size={16} color="var(--slate-11)" />
          </IconButton>
          <Text size="1" style={{ color: 'var(--slate-11)', lineHeight: '16px', fontWeight: 300 }}>
            <Trans i18nKey="workspace.prompts.scopeHint" components={{ bold: <strong /> }} />
          </Text>
        </Flex>

        {/* ── Agent Mode Prompt Section ── */}
        <Box style={{ marginBottom: 20 }}>
          <PromptSectionCard
            iconName="smart_toy"
            testId="prompt-section-agent"
            title={t('workspace.prompts.agentTitle')}
            description={t('workspace.prompts.agentDescription')}
            action={<ResetToDefaultButton disabled={!customPromptAgent} onClick={handleUseDefaultAgent} />}
          >
            <PromptEditor
              label=""
              value={customPromptAgent}
              placeholder={t('workspace.prompts.agentPlaceholder')}
              helperText={t('workspace.prompts.agentHelperText')}
              onChange={setCustomPromptAgent}
              onClear={handleUseDefaultAgent}
            />
          </PromptSectionCard>
        </Box>

        {/* ── Prompt Configuration Callout ── */}
        <PromptConfigCallout />

      </SettingsPageContainer>

      {/* ── Settings Save Bar ── */}
      <SettingsSaveBar
        visible={isDirty}
        onDiscard={handleDiscard}
        onSave={handleSave}
        isSaving={isSaving}
      />
    </Box>
    </ServiceGate>
  );
}
