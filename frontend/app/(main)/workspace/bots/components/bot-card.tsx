'use client';

import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Text, Button } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import type { BotType } from '../types';

// ========================================
// Icon mapping
// ========================================

const BOT_ICON_MAP: Record<BotType, string> = {
  slack: '/icons/connectors/slack.svg',
  discord: '/icons/connectors/discord.svg',
  telegram: '/icons/connectors/telegram.svg',
  github: '/icons/connectors/github.svg',
};

// ========================================
// Props
// ========================================

interface BotCardProps {
  name: string;
  botType: BotType;
  agentName?: string;
  onManage: () => void;
}

// ========================================
// BotCard
// ========================================

export function BotCard({ name, botType, agentName, onManage }: BotCardProps) {
  const { t } = useTranslation();
  const [isHovered, setIsHovered] = useState(false);
  const [iconError, setIconError] = useState(false);

  const iconSrc = BOT_ICON_MAP[botType];

  const BOT_TYPE_LABEL: Record<BotType, string> = {
    slack: t('workspace.bots.types.slack'),
    discord: t('workspace.bots.types.discord'),
    telegram: t('workspace.bots.types.telegram'),
    github: t('workspace.bots.types.github'),
  };

  return (
    <Flex
      direction="column"
      onMouseEnter={() => setIsHovered(true)}
      onMouseLeave={() => setIsHovered(false)}
      style={{
        width: '100%',
        backgroundColor: isHovered ? 'var(--olive-3)' : 'var(--olive-2)',
        border: '1px solid var(--olive-3)',
        borderRadius: 'var(--radius-1)',
        padding: 'var(--space-3)',
        gap: 'var(--space-6)',
        cursor: 'pointer',
        transition: 'background-color 150ms ease',
      }}
    >
      {/* ── Top section: icon + text ── */}
      <Flex direction="column" gap="3" style={{ width: '100%', flex: 1 }}>
        {/* Icon container */}
        <Flex
          align="center"
          justify="center"
          style={{
            width: 'var(--space-8)',
            height: 'var(--space-8)',
            padding: 'var(--space-2)',
            backgroundColor: 'var(--gray-a2)',
            borderRadius: 'var(--radius-1)',
            flexShrink: 0,
          }}
        >
          {iconError ? (
            <MaterialIcon name="smart_toy" size={16} color="var(--gray-11)" />
          ) : (
            <img
              src={iconSrc}
              alt={BOT_TYPE_LABEL[botType]}
              width={16}
              height={16}
              onError={() => setIconError(true)}
              style={{ display: 'block', objectFit: 'contain' }}
            />
          )}
        </Flex>

        {/* Name + type + agent */}
        <Flex direction="column" gap="1" style={{ width: '100%' }}>
          <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>
            {name}
          </Text>
          <Text size="2" style={{ color: 'var(--gray-11)' }}>
            {BOT_TYPE_LABEL[botType]}
          </Text>
          <Text
            size="1"
            style={{
              color: 'var(--gray-11)',
              overflow: 'hidden',
              textOverflow: 'ellipsis',
              whiteSpace: 'nowrap',
            }}
          >
            {agentName || t('workspace.bots.defaultAssistant')}
          </Text>
        </Flex>
      </Flex>

      {/* ── Bottom action: Manage button ── */}
      <ManageButton onClick={onManage} />
    </Flex>
  );
}

// ========================================
// Sub-components
// ========================================

function ManageButton({ onClick }: { onClick: () => void }) {
  const { t } = useTranslation();
  const isMobile = useIsMobile();

  return (
    <Button
      type="button"
      size="2"
      variant="soft"
      color="gray"
      onClick={(e) => {
        e.stopPropagation();
        onClick();
      }}
      style={{ width: '100%', height: isMobile ? 44 : undefined }}
    >
      <MaterialIcon name="settings" size={16} color="currentColor" />
      {t('workspace.actions.cta.manage')}
    </Button>
  );
}
