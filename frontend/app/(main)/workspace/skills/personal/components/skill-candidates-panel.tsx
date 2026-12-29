'use client';

import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, ScrollArea, Text } from '@radix-ui/themes';
import { EmptyState } from '@/app/components/ui/empty-state';
import { Card } from '@/app/components/ui/card';
import { Badge } from '@/app/components/ui/badge';
import { Button } from '@/app/components/ui/button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { Fold } from '@/app/components/ui/fold';
import { WorkspaceRightPanel } from '../../../components';
import { toast } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api';
import { useSkillsStore } from '../store';
import { SkillsApi, isCandidateGoneError } from '../api';
import type { SkillCandidate } from '../types';

// ========================================
// Component
// ========================================

/**
 * Governance review queue for `SkillManager`'s learning loop — candidates the
 * agent runtime proposed while operating (see `SkillGovernor`) surface here
 * for a human approve/reject before they become real, listable skills.
 */
export function SkillCandidatesPanel() {
  const { t } = useTranslation();
  const {
    candidatesPanelOpen,
    closeCandidatesPanel,
    candidates,
    setCandidates,
    setSkills,
    openEditorPanel,
  } = useSkillsStore();
  const [loading, setLoading] = useState(false);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [expandedId, setExpandedId] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    setLoading(true);
    try {
      setCandidates(await SkillsApi.getPendingCandidates());
    } catch (error) {
      toastApiFailure(error, t('workspace.skills.toasts.loadError'));
    } finally {
      setLoading(false);
    }
  }, [setCandidates, t]);

  useEffect(() => {
    if (candidatesPanelOpen) refresh();
  }, [candidatesPanelOpen, refresh]);

  const handleApprove = useCallback(async (candidate: SkillCandidate) => {
    setBusyId(candidate.candidate_id);
    try {
      await SkillsApi.approveCandidate(candidate.candidate_id);
      toast.success(t('workspace.skills.toasts.candidateApproved', { name: candidate.name }));
      await refresh();
      setSkills(await SkillsApi.listSkills());
    } catch (error) {
      if (isCandidateGoneError(error)) {
        toast.info(t('workspace.skills.toasts.candidateGone'));
        await refresh();
      } else {
        toastApiFailure(error, t('workspace.skills.toasts.candidateActionError'));
      }
    } finally {
      setBusyId(null);
    }
  }, [refresh, setSkills, t]);

  const handleReject = useCallback(async (candidate: SkillCandidate) => {
    setBusyId(candidate.candidate_id);
    try {
      await SkillsApi.rejectCandidate(candidate.candidate_id);
      toast.success(t('workspace.skills.toasts.candidateRejected', { name: candidate.name }));
      await refresh();
    } catch (error) {
      if (isCandidateGoneError(error)) {
        toast.info(t('workspace.skills.toasts.candidateGone'));
        await refresh();
      } else {
        toastApiFailure(error, t('workspace.skills.toasts.candidateActionError'));
      }
    } finally {
      setBusyId(null);
    }
  }, [refresh, t]);

  const handleEditAndApprove = useCallback((candidate: SkillCandidate) => {
    closeCandidatesPanel();
    openEditorPanel(null, {
      prefillName: candidate.name,
      prefillDescription: candidate.description ?? '',
      prefillBody: candidate.body ?? '',
      prefillCategory: candidate.category ?? undefined,
      prefillSubcategory: candidate.subcategory ?? undefined,
      prefillTags: candidate.tags ?? [],
      candidateId: candidate.candidate_id,
    });
  }, [closeCandidatesPanel, openEditorPanel]);

  const toggleExpand = (id: string) => {
    setExpandedId((prev) => (prev === id ? null : id));
  };

  return (
    <WorkspaceRightPanel
      open={candidatesPanelOpen}
      onOpenChange={(open) => { if (!open) closeCandidatesPanel(); }}
      title={t('workspace.skills.candidates.title')}
      icon={<MaterialIcon name="auto_awesome" size={20} color="var(--text-primary)" />}
      hideFooter
    >
      {loading ? (
        <ListSkeleton variant="two-line" count={4} statusLabel={t('workspace.skills.loading')} />
      ) : candidates.length === 0 ? (
        <EmptyState
          icon={<MaterialIcon name="check_circle" size={32} color="var(--text-secondary)" />}
          title={t('workspace.skills.candidates.empty')}
        />
      ) : (
        <Flex direction="column" gap="3">
          <Text size="1" style={{ color: 'var(--text-secondary)' }}>{t('workspace.skills.candidates.subtitle')}</Text>
          {candidates.map((candidate) => {
            const isExpanded = expandedId === candidate.candidate_id;
            return (
              <Card key={candidate.candidate_id} padding="sm" surface={isExpanded ? 'subtle' : 'raised'}>
                <Flex direction="column" gap="2">
                  <Flex align="center" gap="2">
                    <MaterialIcon name="auto_awesome" size={16} color="var(--amber-11)" />
                    <Text size="2" weight="medium" style={{ color: 'var(--text-primary)', flex: 1 }}>{candidate.name}</Text>
                    {candidate.category && (
                      <Badge>{candidate.category}</Badge>
                    )}
                  </Flex>
                  {candidate.description && (
                    <Text size="1" style={{ color: 'var(--text-secondary)' }}>{candidate.description}</Text>
                  )}

                  {/* Expanded body view */}
                  <Fold open={isExpanded && !!candidate.body}>
                    <ScrollArea
                      style={{
                        maxHeight: 240,
                        border: '1px solid var(--border-default)',
                        borderRadius: 'var(--radius-1)',
                        padding: 'var(--space-2)',
                        background: 'var(--surface-raised)',
                        marginTop: 4,
                      }}
                    >
                      <Text
                        as="div"
                        size="1"
                        style={{
                          fontFamily: 'monospace',
                          whiteSpace: 'pre-wrap',
                          wordBreak: 'break-word',
                          color: 'var(--text-secondary)',
                        }}
                      >
                        {candidate.body}
                      </Text>
                    </ScrollArea>
                  </Fold>

                  {/* Source trajectory summary if present */}
                  <Fold open={isExpanded && !!candidate.source_trajectory_summary}>
                    <Flex direction="column" gap="1" style={{ marginTop: 4 }}>
                      <Text size="1" weight="medium" style={{ color: 'var(--text-secondary)' }}>
                        How it was learned:
                      </Text>
                      <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                        {candidate.source_trajectory_summary}
                      </Text>
                    </Flex>
                  </Fold>

                  <Flex gap="2" align="center" wrap="wrap" mt="1">
                    <Button
                      intent="secondary"
                      size="sm"
                      icon={isExpanded ? 'visibility_off' : 'visibility'}
                      onClick={() => toggleExpand(candidate.candidate_id)}
                    >
                      {isExpanded ? t('workspace.skills.candidates.hide') : t('workspace.skills.candidates.view')}
                    </Button>
                    <Button
                      intent="accent"
                      size="sm"
                      icon="edit"
                      onClick={() => handleEditAndApprove(candidate)}
                      disabled={!!busyId}
                    >
                      {t('workspace.skills.candidates.editAndApprove')}
                    </Button>
                    <Button
                      size="sm"
                      onClick={() => handleApprove(candidate)}
                      loading={busyId === candidate.candidate_id}
                      disabled={!!busyId && busyId !== candidate.candidate_id}
                    >
                      {t('workspace.skills.candidates.approve')}
                    </Button>
                    <Button
                      intent="dangerQuiet"
                      size="sm"
                      onClick={() => handleReject(candidate)}
                      disabled={!!busyId}
                    >
                      {t('workspace.skills.candidates.reject')}
                    </Button>
                  </Flex>
                </Flex>
              </Card>
            );
          })}
        </Flex>
      )}
    </WorkspaceRightPanel>
  );
}
