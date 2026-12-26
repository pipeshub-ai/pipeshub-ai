'use client';

import { CardGridSkeleton } from '@/app/components/data-display/page-skeletons';
import { useTranslation } from 'react-i18next';
import { Flex, Grid, Heading, Text, Button } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { WorkspaceHeaderIconButton } from '../../components';
import type { SlackBotConfig, AgentOption } from '../types';
import { BotCard } from './bot-card';
import { SlackIdentityLinks } from './slack-identity-links';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { pagePaddingX } from '@/app/components/ui/responsive';
import { PAGE_PADDING_TOP, usePagePaddingTop } from '@/app/(main)/workspace/components/settings-page-container';
import { HeaderOverflowMenu } from '@/app/(main)/workspace/components/header-overflow-menu';
import { LoadFailed } from '@/app/(main)/workspace/components/load-failed';
import { WorkspaceDocsButton } from '@/app/(main)/workspace/components/workspace-docs-button';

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
  const pagePaddingTop = usePagePaddingTop(PAGE_PADDING_TOP);
  const { t } = useTranslation();
  const agentMap = new Map(agents.map((a) => [a.id, a.name]));
  return (
    <Flex
      direction="column"
      gap="5"
      style={{
        width: '100%',
        height: '100%',
        paddingTop: pagePaddingTop,
        paddingBottom: 64,
        paddingInline: pagePaddingX(100),
        overflowY: 'auto',
        background: 'linear-gradient(to bottom, var(--olive-2), var(--olive-1))',
      }}
    >
      {/* ── Header ── */}
      <Flex justify="between" align="start" wrap="wrap" gap="3" style={{ width: '100%' }}>
        <Flex direction="column" gap="2" style={{ flex: '1 1 240px', minWidth: 0 }}>
          <Heading size="5" weight="medium" style={{ color: 'var(--gray-12)' }}>
            {t('workspace.bots.title')}
          </Heading>
          <Text size="2" style={{ color: 'var(--gray-11)' }}>
            {t('workspace.bots.subtitle')}
          </Text>
        </Flex>

        <Flex align="center" gap="2" style={{ flexShrink: 0 }}>
          <CreateBotButton onClick={onCreateBot} />
          {isMobile ? (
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
          ) : (
            <>
              <WorkspaceHeaderIconButton icon="refresh" onClick={onRefresh} aria-label={t('action.refresh')} />
              <WorkspaceDocsButton href="https://docs.pipeshub.com/integrations" />
            </>
          )}
        </Flex>
      </Flex>

      {/* ── Content ── */}
      {isLoading ? (
        <CardGridSkeleton columns={{ initial: '1', sm: '2', md: '3', lg: '4' }}  label={t('workspace.bots.loading')} />
      ) : configs.length === 0 && onRetry ? (
        <LoadFailed onRetry={onRetry} />
      ) : configs.length === 0 ? (
        <EmptyState onAdd={onCreateBot} />
      ) : (
        <Grid
          columns={{ initial: '1', sm: '2', md: '3', lg: '4' }}
          gap="4"
          style={{ width: '100%' }}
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
        </Grid>
      )}
      {!isLoading && configs.length > 0 ? <SlackIdentityLinks /> : null}
    </Flex>
  );
}

// ========================================
// Sub-components
// ========================================

function CreateBotButton({ onClick }: { onClick: () => void }) {
  const { t } = useTranslation();
  return (
    <Button type="button" size="2" className="touch-hit" onClick={onClick}>
      <MaterialIcon name="add" size={16} color="currentColor" />
      {t('workspace.bots.createBot')}
    </Button>
  );
}

function EmptyState({ onAdd }: { onAdd: () => void }) {
  const { t } = useTranslation();

  return (
    <Flex
      direction="column"
      align="center"
      justify="center"
      gap="3"
      style={{ width: '100%', flex: 1, paddingTop: 80 }}
    >
      <MaterialIcon name="smart_toy" size={48} color="var(--gray-11)" />
      <Text size="3" weight="medium" style={{ color: 'var(--gray-12)' }}>
        {t('workspace.bots.noBots')}
      </Text>
      <Text size="2" style={{ color: 'var(--gray-11)', textAlign: 'center', maxWidth: 420 }}>
        {t('workspace.bots.setupFirstBot')}
      </Text>
      <Flex style={{ marginTop: 'var(--space-2)' }}>
        <CreateBotButton onClick={onAdd} />
      </Flex>
    </Flex>
  );
}
