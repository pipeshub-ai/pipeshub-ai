'use client';

import { useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { Button } from '@/app/components/ui/button';
import { EmptyState, NoResults } from '@/app/components/ui/empty-state';
import { IconButton } from '@/app/components/ui/icon-button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { Notice } from '@/app/components/ui/notice';
import { SearchField } from '@/app/components/ui/search-field';
import { SegmentedTabs } from '@/app/components/ui/segmented-tabs';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { lower } from '@/lib/utils/safe';
import {
  CatalogGrid,
  CatalogGridSkeleton,
  CatalogToolbar,
} from '@/app/(main)/workspace/components/catalog-card';
import { HeaderOverflowMenu } from '@/app/(main)/workspace/components/header-overflow-menu';
import { LoadFailed } from '@/app/(main)/workspace/components/load-failed';
import { SettingsPageContainer } from '@/app/(main)/workspace/components/settings-page-container';
import { SettingsPageHeader } from '@/app/(main)/workspace/components/settings-page-header';
import { WorkspaceDocsButton } from '@/app/(main)/workspace/components/workspace-docs-button';
import type { SkillMetadata } from '../types';
import type { SkillsPageAction } from './skills-page-extras';
import { SkillCard, isSharedWithMe } from './skill-card';

// ========================================
// Props
// ========================================

interface SkillPageLayoutProps {
  skills: SkillMetadata[];
  isLoading: boolean;
  /** Set when the list request failed; shown with a retry instead of the empty state. */
  error?: string | null;
  pendingCandidateCount: number;
  /** An action the build adds to the header (`useSkillsPageAction`); a badge of 0 hides it. */
  extraAction?: Pick<SkillsPageAction, 'label' | 'icon' | 'badge' | 'onSelect'> | null;
  onCreateSkill: () => void;
  onImportSkill: () => void;
  onOpenCandidates: () => void;
  onRefresh: () => void;
  onManage: (name: string) => void;
  onToggleAvailability?: (skill: SkillMetadata, nextEnabled: boolean) => void;
  onShare?: (skill: SkillMetadata) => void;
}

// ========================================
// Component
// ========================================

export function SkillPageLayout({
  skills,
  isLoading,
  error = null,
  pendingCandidateCount,
  extraAction = null,
  onCreateSkill,
  onImportSkill,
  onOpenCandidates,
  onRefresh,
  onManage,
  onToggleAvailability,
  onShare,
}: SkillPageLayoutProps) {
  const isMobile = useIsMobile();
  const { t } = useTranslation();
  const [query, setQuery] = useState('');
  const [sharedOnly, setSharedOnly] = useState(false);
  const anyShared = skills.some(isSharedWithMe);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    const shown = sharedOnly ? skills.filter(isSharedWithMe) : skills;
    if (!q) return shown;
    return shown.filter(
      (s) =>
        lower(s.name).includes(q) ||
        lower(s.description).includes(q) ||
        lower(s.category).includes(q)
    );
  }, [skills, query, sharedOnly]);

  return (
    <SettingsPageContainer>
      <SettingsPageHeader
        title={t('workspace.skills.title')}
        subtitle={t('workspace.skills.subtitle')}
        actions={
          isMobile ? (
            <>
              <CreateSkillButton onClick={onCreateSkill} />
              <HeaderOverflowMenu
                items={[
                  ...(pendingCandidateCount > 0
                    ? [{ label: t('workspace.skills.reviewCandidates'), icon: 'auto_awesome', onSelect: onOpenCandidates }]
                    : []),
                  ...(extraAction && extraAction.badge > 0
                    ? [{ label: extraAction.label, icon: extraAction.icon, onSelect: extraAction.onSelect }]
                    : []),
                  { label: t('workspace.skills.importSkill'), icon: 'download', onSelect: onImportSkill },
                  { label: t('action.refresh'), icon: 'refresh', onSelect: onRefresh },
                  {
                    label: t('workspace.actions.documentation'),
                    icon: 'open_in_new',
                    onSelect: () => window.open('https://docs.pipeshub.com/agents/skills', '_blank'),
                  },
                ]}
              />
            </>
          ) : (
            <>
              <WorkspaceDocsButton href="https://docs.pipeshub.com/agents/skills" />
              <IconButton
                intent="secondary"
                size="md"
                icon="refresh"
                tooltip
                aria-label={t('action.refresh')}
                onClick={onRefresh}
              />
              {pendingCandidateCount > 0 && (
                <CountButton
                  icon="auto_awesome"
                  label={t('workspace.skills.reviewCandidates')}
                  count={pendingCandidateCount}
                  onClick={onOpenCandidates}
                />
              )}
              {extraAction && extraAction.badge > 0 && (
                <CountButton icon={extraAction.icon} label={extraAction.label} count={extraAction.badge} onClick={extraAction.onSelect} />
              )}
              <ImportButton onClick={onImportSkill} />
              <CreateSkillButton onClick={onCreateSkill} />
            </>
          )
        }
      />

      <Flex direction="column" gap="5">
        {skills.length > 0 && (
          <CatalogToolbar
            tabs={
              (anyShared || sharedOnly) && (
                <SegmentedTabs
                  value={sharedOnly ? 'shared' : 'all'}
                  onValueChange={(value) => setSharedOnly(value === 'shared')}
                  items={[
                    { value: 'all', label: t('workspace.skills.sharing.filterAll') },
                    { value: 'shared', label: t('workspace.skills.sharing.filterShared') },
                  ]}
                />
              )
            }
            search={
              <SearchField placeholder={t('workspace.skills.searchPlaceholder')} value={query} onChange={setQuery} />
            }
          />
        )}

        {/* A failed refresh keeps the cards it already had; say so instead of showing stale data silently. */}
        {!isLoading && error && skills.length > 0 && (
          <Notice
            tone="danger"
            role="alert"
            action={
              <Button intent="secondary" size="sm" onClick={onRefresh}>
                {t('action.tryAgain')}
              </Button>
            }
          >
            {error}
          </Notice>
        )}

        {/* A refresh keeps the skills already shown; the skeleton is only for a page with none yet. */}
        {isLoading && skills.length === 0 ? (
          <CatalogGridSkeleton label={t('workspace.skills.loading')} />
        ) : error && skills.length === 0 ? (
          <LoadFailed title={error} onRetry={onRefresh} />
        ) : skills.length === 0 ? (
          <EmptyState
            icon={<MaterialIcon name="psychology" size={32} color="var(--text-secondary)" />}
            title={t('workspace.skills.emptyTitle')}
            description={t('workspace.skills.emptyDescription')}
            action={
              <Flex gap="2" wrap="wrap" justify="center">
                <ImportButton onClick={onImportSkill} />
                <CreateSkillButton onClick={onCreateSkill} />
              </Flex>
            }
          />
        ) : (
          <CatalogGrid
            empty={
              <NoResults title={t('workspace.skills.noResults')} description={t('workspace.users.noFilterResultsHint')} />
            }
          >
            {filtered.map((skill) => (
              <SkillCard
                key={skill.name}
                skill={skill}
                onManage={() => onManage(skill.name)}
                onToggleAvailability={onToggleAvailability}
                onShare={onShare}
              />
            ))}
          </CatalogGrid>
        )}
      </Flex>
    </SettingsPageContainer>
  );
}

function CountButton({ icon, label, count, onClick }: { icon: string; label: string; count: number; onClick: () => void }) {
  return (
    <Button intent="secondary" icon={icon} type="button" onClick={onClick}>
      {label}
      <Badge tone="warning" className="pop-in">
        {count}
      </Badge>
    </Button>
  );
}

function ImportButton({ onClick }: { onClick: () => void }) {
  const { t } = useTranslation();
  return (
    <Button intent="secondary" icon="download" type="button" onClick={onClick}>
      {t('workspace.skills.importSkill')}
    </Button>
  );
}

function CreateSkillButton({ onClick }: { onClick: () => void }) {
  const { t } = useTranslation();
  return (
    <Button icon="add" type="button" onClick={onClick}>
      {t('workspace.skills.createSkill')}
    </Button>
  );
}
