'use client';

import { useTranslation } from 'react-i18next';
import { Flex } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { IconButton } from '@/app/components/ui/icon-button';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { CatalogGrid, CatalogGridSkeleton } from '@/app/(main)/workspace/components/catalog-card';
import { EntityEmptyState } from '@/app/(main)/workspace/components/entity-empty-state';
import { HeaderOverflowMenu } from '@/app/(main)/workspace/components/header-overflow-menu';
import { LoadFailed } from '@/app/(main)/workspace/components/load-failed';
import { SettingsPageContainer } from '@/app/(main)/workspace/components/settings-page-container';
import { SettingsPageHeader } from '@/app/(main)/workspace/components/settings-page-header';
import { WorkspaceDocsButton } from '@/app/(main)/workspace/components/workspace-docs-button';
import type { SlackBotConfig, AgentOption } from '../types';
import { BotCard } from './bot-card';
import { SlackIdentityLinks } from './slack-identity-links';

const DEFAULT_ASSISTANT_ID = '__default_assistant__';

// ========================================
// Props
// ========================================

interface BotPageLayoutProps {
  configs: SlackBotConfig[];
  agents: AgentOption[];
  /** The agent list arrived whole, so an agent absent from it is a deleted one. */
  agentsComplete: boolean;
  isLoading: boolean;
  /** Set when the bots could not be read. */
  onRetry?: () => void;
  onCreateBot: () => void;
  onRefresh: () => void;
  onManage: (configId: string) => void;
}

// ========================================
// Component
// ========================================

export function BotPageLayout({
  configs,
  agents,
  agentsComplete,
  isLoading,
  onRetry,
  onCreateBot,
  onRefresh,
  onManage,
}: BotPageLayoutProps) {
  const isMobile = useIsMobile();
  const { t } = useTranslation();
  const agentMap = new Map(agents.map((a) => [a.id, a.name]));
  const createButton = (
    <Button icon="add" type="button" onClick={onCreateBot}>
      {t('workspace.bots.createBot')}
    </Button>
  );

  return (
    <SettingsPageContainer>
      <SettingsPageHeader
        title={t('workspace.bots.title')}
        subtitle={t('workspace.bots.subtitle')}
        actions={
          isMobile ? (
            <>
              {createButton}
              <HeaderOverflowMenu
                items={[
                  { label: t('action.refresh'), icon: 'refresh', onSelect: onRefresh },
                  {
                    label: t('workspace.actions.documentation'),
                    icon: 'open_in_new',
                    onSelect: () => window.open('https://docs.pipeshub.com/integrations', '_blank'),
                  },
                ]}
              />
            </>
          ) : (
            <>
              <WorkspaceDocsButton href="https://docs.pipeshub.com/integrations" />
              <IconButton
                intent="secondary"
                size="md"
                icon="refresh"
                tooltip
                aria-label={t('action.refresh')}
                onClick={onRefresh}
              />
              {createButton}
            </>
          )
        }
      />

      <Flex direction="column" gap="5">
        {isLoading ? (
          <CatalogGridSkeleton label={t('workspace.bots.loading')} />
        ) : (
          <CatalogGrid
            empty={
              onRetry ? (
                <LoadFailed onRetry={onRetry} />
              ) : (
                <EntityEmptyState
                  icon="smart_toy"
                  title={t('workspace.bots.noBots')}
                  description={t('workspace.bots.setupFirstBot')}
                  ctaLabel={t('workspace.bots.createBot')}
                  ctaIcon="add"
                  onCtaClick={onCreateBot}
                />
              )
            }
          >
            {configs.map((config) => {
              const isDefault =
                !config.agentId ||
                config.agentId === DEFAULT_ASSISTANT_ID ||
                (agentsComplete && !agentMap.has(config.agentId));
              const agentName = isDefault
                ? t('workspace.bots.defaultAssistant')
                : agentMap.get(config.agentId!) ?? config.agentId;
              return (
                <BotCard
                  key={config.id}
                  name={config.name}
                  botType="slack"
                  agentName={agentName}
                  onManage={() => onManage(config.id)}
                />
              );
            })}
          </CatalogGrid>
        )}
        {!isLoading && configs.length > 0 ? <SlackIdentityLinks /> : null}
      </Flex>
    </SettingsPageContainer>
  );
}
