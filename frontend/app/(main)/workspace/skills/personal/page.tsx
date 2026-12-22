'use client';

import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { toast } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api';
import { describeFailure } from '@/lib/api/error-description';
import { ServiceGate } from '@/app/components/ui/service-gate';
import { useFeatureFlagGuard } from '@/lib/hooks/use-feature-flag-guard';
import { selectSkillsEnabled } from '@/lib/store/feature-flags-store';
import { useSkillsStore } from './store';
import { SkillsApi } from './api';
import type { SkillMetadata } from './types';
import {
  SkillPageLayout,
  SkillEditorPanel,
  SkillImportDialog,
  SkillCandidatesPanel,
  SkillShareSidebar,
} from './components';
import { useSkillsPageAction } from '@/config';
import { ShadowedCommandsNotice } from './components/skill-command-tab';

// ========================================
// Page
// ========================================

export default function PersonalSkillsPage() {
  const { t } = useTranslation();
  const { ready } = useFeatureFlagGuard(selectSkillsEnabled);
  const {
    skills,
    candidates,
    isLoading,
    error,
    setSkills,
    updateSkillMetadata,
    setCandidates,
    setLoading,
    setError,
    openCreateEditor,
    openEditEditor,
    openImportDialog,
    openCandidatesPanel,
  } = useSkillsStore();
  const fetchData = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [skillsResult, candidatesResult] = await Promise.allSettled([
        SkillsApi.listSkills(),
        SkillsApi.getPendingCandidates(),
      ]);

      if (skillsResult.status === 'fulfilled') {
        setSkills(skillsResult.value);
      } else {
        // The page says why the list did not load (a refusal, the service being down), under its own title.
        const reason = describeFailure(skillsResult.reason);
        setError(reason ? `${t('workspace.skills.errors.loadSkills')}. ${reason}` : t('workspace.skills.errors.loadSkills'));
      }
      if (candidatesResult.status === 'fulfilled') {
        setCandidates(candidatesResult.value);
      }
    } catch {
      setError(t('workspace.skills.errors.loadData'));
    } finally {
      setLoading(false);
    }
  }, [setSkills, setCandidates, setLoading, setError, t]);

  useEffect(() => {
    // Avoids a 403 toast if the flag was just disabled and this page is
    // mid-redirect (`useFeatureFlagGuard` handles the navigate-away).
    if (!ready) return;
    fetchData();
  }, [ready, fetchData]);

  const [sharing, setSharing] = useState<SkillMetadata | null>(null);

  const extraAction = useSkillsPageAction({ onClosed: () => void fetchData() });

  const handleRefresh = useCallback(() => {
    fetchData();
    toast.success(t('workspace.skills.refreshed'));
  }, [fetchData, t]);

  const handleToggleAvailability = useCallback(
    async (skill: SkillMetadata, nextEnabled: boolean) => {
      const previousStatus = skill.status;
      const optimisticStatus = nextEnabled ? 'active' : 'disabled';
      updateSkillMetadata(skill.name, { status: optimisticStatus });
      try {
        const updated = nextEnabled
          ? await SkillsApi.enableSkill(skill.name)
          : await SkillsApi.disableSkill(skill.name);
        updateSkillMetadata(skill.name, updated);
        toast.success(
          nextEnabled
            ? t('workspace.skills.toasts.enabled', { name: skill.name })
            : t('workspace.skills.toasts.disabled', { name: skill.name })
        );
      } catch (error) {
        updateSkillMetadata(skill.name, { status: previousStatus });
        toastApiFailure(error, t('workspace.skills.toasts.toggleError'));
      }
    },
    [updateSkillMetadata, t]
  );

  return (
    <ServiceGate services={['query']}>
      <ShadowedCommandsNotice skills={skills} />
      <SkillPageLayout
        skills={skills}
        isLoading={isLoading}
        error={error}
        pendingCandidateCount={candidates.length}
        onCreateSkill={openCreateEditor}
        onImportSkill={openImportDialog}
        onOpenCandidates={openCandidatesPanel}
        extraAction={extraAction}
        onRefresh={handleRefresh}
        onManage={openEditEditor}
        onToggleAvailability={handleToggleAvailability}
        onShare={setSharing}
      />
      <SkillShareSidebar skill={sharing} onClose={() => setSharing(null)} onChanged={() => void fetchData()} />
      <SkillEditorPanel />
      <SkillImportDialog />
      <SkillCandidatesPanel />
      {extraAction?.panel}
    </ServiceGate>
  );
}
