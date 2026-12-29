'use client';

import { PromptsSkeleton } from '@/app/(main)/workspace/components/settings-skeletons';
import React, { useCallback, useEffect, useState } from 'react';
import { Trans, useTranslation } from 'react-i18next';
import { useRouter } from 'next/navigation';
import { Box, Flex, Text, TextArea } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { Notice } from '@/app/components/ui/notice';
import { SettingsPageHeader, SettingsSaveBar, SettingsSection } from '../components';
import { LoadFailed } from '../components/load-failed';
import { WorkspaceDocsButton } from '../components/workspace-docs-button';
import { useToastStore } from '@/lib/store/toast-store';
import { describeFailure, isUntoldFailure } from '@/lib/api/error-description';
import { useUserStore, selectIsAdmin, selectIsProfileInitialized } from '@/lib/store/user-store';
import { ServiceGate } from '@/app/components/ui/service-gate';
import { PromptsApi } from './api';
import { SettingsPageContainer } from '@/app/(main)/workspace/components/settings-page-container';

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
      if (isUntoldFailure(err)) return;
      // Our own toast replaces the API client's, so it carries the server's reason and reference, with Try again.
      addToast({
        variant: 'error',
        title: t('workspace.prompts.toasts.saveError'),
        description: describeFailure(err, t('errorToast.somethingWentWrongDescription')),
        action: { label: t('action.tryAgain'), onClick: handleSave },
      });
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

  const header = (
    <SettingsPageHeader
      title={t('workspace.prompts.customInstructionsTitle')}
      subtitle={t('workspace.prompts.customInstructionsDescription')}
      actions={
        <WorkspaceDocsButton
          href="https://docs.pipeshub.com/workspace/prompts"
          label={t('workspace.bots.documentation')}
        />
      }
    />
  );

  if (loadError) {
    return (
      <Box style={{ height: '100%', overflowY: 'auto' }}>
        <SettingsPageContainer>
          {header}
          <LoadFailed title={t('workspace.prompts.loadError.title')} onRetry={() => void load()} />
        </SettingsPageContainer>
      </Box>
    );
  }

  return (
    <ServiceGate services={['query']}>
    <Box style={{ height: '100%', overflowY: 'auto' }}>
      <SettingsPageContainer>
        {header}

        <Flex direction="column" gap="5">
          <Notice>
            <Trans i18nKey="workspace.prompts.scopeHint" components={{ bold: <strong /> }} />
          </Notice>

          <Box data-testid="prompt-section-agent">
            <SettingsSection
              title={t('workspace.prompts.agentTitle')}
              description={t('workspace.prompts.agentDescription')}
              gap="3"
              rightAction={
                <Button intent="secondary" disabled={!customPromptAgent} onClick={() => setCustomPromptAgent('')}>
                  {t('workspace.prompts.resetToDefault')}
                </Button>
              }
            >
              <TextArea
                rows={6}
                aria-label={t('workspace.prompts.agentTitle')}
                placeholder={t('workspace.prompts.agentPlaceholder')}
                value={customPromptAgent}
                onChange={(e) => setCustomPromptAgent(e.target.value)}
                style={{ resize: 'vertical' }}
              />
              <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                {t('workspace.prompts.agentHelperText')}
              </Text>
            </SettingsSection>
          </Box>

          <Notice title={t('workspace.prompts.configCalloutTitle')}>
            {t('workspace.prompts.configCalloutDescription')}
          </Notice>
        </Flex>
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
