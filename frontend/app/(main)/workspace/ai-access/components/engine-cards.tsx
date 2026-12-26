'use client';

import React, { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Badge, Box, Button, Flex, Link as RadixLink, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { engineName } from '../../ai-accounts/access-copy';
import { ENGINES_GUIDE_URL, engineCards, type EngineCard, type EngineCardState } from '../../ai-accounts/engine-setup';
import type { CodingEngineView } from '../../ai-accounts/types';
import { setupCheckName } from './engine-setup-checklist';
import { ThemeableAssetIcon } from '@/app/components/ui/themeable-asset-icon';
import { SettingsSection } from '../../components/settings-section';
import { Fold } from '@/app/components/ui/fold';

const BADGE: Readonly<Record<EngineCardState, { color: 'green' | 'amber' | 'gray'; key: string }>> = {
  ready: { color: 'green', key: 'aiAccounts.codingEngine.cards.ready' },
  needs_setup: { color: 'amber', key: 'aiAccounts.codingEngine.cards.needsSetup' },
  off_for_org: { color: 'gray', key: 'aiAccounts.codingEngine.cards.offForOrg' },
};

/** Each engine's own mark; one not listed here gets a terminal glyph. */
const ENGINE_ICONS: Readonly<Record<string, string>> = {
  opencode: '/icons/ai-models/opencode.svg',
  codex: '/icons/ai-models/openai.svg',
  claude_code: '/icons/ai-models/claude-color.svg',
  'acp-opencode': '/icons/ai-models/opencode.svg',
  'acp-gemini': '/icons/ai-models/gemini-color.svg',
  'acp-goose': '/icons/ai-models/goose.svg',
  'acp-qwen': '/icons/ai-models/qwen.svg',
  'acp-dsh': '/icons/ai-models/deepseek-color.svg',
};

/**
 * One row per engine the org allows, each in one state: Ready, Needs setup (naming the checks) or Off for your org.
 * When several engines all need the same checks, those are named once above the rows. Engines that can never run on
 * this server (an ACP engine without a signed profile) sit in a collapsed group.
 */
export function EngineCards({ view }: { view: CodingEngineView }) {
  const { t } = useTranslation();
  const [showUnavailable, setShowUnavailable] = useState(false);
  const { cards, unavailable } = engineCards(view);
  if (cards.length === 0 && unavailable.length === 0) return null;
  const needs = cards.filter((card) => card.checks.length > 0).map((card) => checkNames(card));
  const sharedNeeds = needs.length > 1 && needs.every((names) => names === needs[0]) ? needs[0] : null;
  return (
    <SettingsSection
      title={t('aiAccounts.codingEngine.cards.title')}
      description={sharedNeeds === null ? undefined : t('aiAccounts.codingEngine.cards.needs', { checks: sharedNeeds })}
    >
      <div className="hairline-rows" data-testid="engine-cards">
        {cards.map((card) => (
          <EngineRow key={card.kind} card={card} showNeeds={sharedNeeds === null} />
        ))}
      </div>
      {unavailable.length > 0 && (
        <Box>
          <Button
            type="button"
            size="1"
            variant="ghost"
            color="gray"
            aria-expanded={showUnavailable}
            onClick={() => setShowUnavailable((open) => !open)}
            data-testid="engine-cards-unavailable-toggle"
          >
            <MaterialIcon name={showUnavailable ? 'expand_less' : 'expand_more'} size={16} />
            {t('aiAccounts.codingEngine.cards.unavailableGroup')}
          </Button>
          <Fold open={showUnavailable}>
            <Flex direction="column" gap="1" style={{ marginTop: 'var(--space-2)' }} data-testid="engine-cards-unavailable">
              <Text size="1" color="gray">
                {t('aiAccounts.codingEngine.cards.unavailableHelp')}
              </Text>
              {unavailable.map((card) => (
                <Text key={card.kind} size="2">
                  {engineName(card.kind)}
                </Text>
              ))}
            </Flex>
          </Fold>
        </Box>
      )}
    </SettingsSection>
  );
}

const checkNames = (card: EngineCard): string => card.checks.map(setupCheckName).join(', ');

function EngineRow({ card, showNeeds }: { card: EngineCard; showNeeds: boolean }) {
  const { t } = useTranslation();
  const badge = BADGE[card.state];
  const icon = ENGINE_ICONS[card.kind];
  return (
    <Flex align="center" gap="3" data-testid={`engine-card-${card.kind}`} data-state={card.state}>
      <Flex
        align="center"
        justify="center"
        style={{ width: 32, height: 32, flexShrink: 0, borderRadius: 'var(--radius-2)', backgroundColor: 'var(--gray-a3)' }}
      >
        {icon ? (
          <ThemeableAssetIcon src={icon} size={18} color="var(--gray-12)" variant="flat" />
        ) : (
          <MaterialIcon name="terminal" size={18} color="var(--gray-11)" />
        )}
      </Flex>
      <Flex direction="column" style={{ flex: 1, minWidth: 0 }}>
        <Flex align="baseline" gap="2" wrap="wrap">
          <Text size="2" weight="medium">
            {engineName(card.kind)}
          </Text>
          {card.version && (
            <Text size="1" color="gray">
              {t('aiAccounts.codingEngine.cards.version', { version: card.version })}
            </Text>
          )}
        </Flex>
        {showNeeds && card.checks.length > 0 && (
          <Text size="1" style={{ color: 'var(--slate-11)' }}>
            {t('aiAccounts.codingEngine.cards.needs', { checks: checkNames(card) })}
          </Text>
        )}
        {card.kind === 'claude_code' && (
          // Claude Code is never pulled: its image is built on the server from the admin's own claude binary.
          <Text size="1" style={{ color: 'var(--slate-11)' }}>
            {t('aiAccounts.codingEngine.cards.claudeCodeByo')}{' '}
            <RadixLink href={ENGINES_GUIDE_URL} target="_blank" rel="noopener noreferrer">
              {t('aiAccounts.codingEngine.cards.adminGuide')}
            </RadixLink>
          </Text>
        )}
      </Flex>
      <Badge color={badge.color} variant="soft" style={{ flexShrink: 0 }}>
        {t(badge.key)}
      </Badge>
    </Flex>
  );
}
