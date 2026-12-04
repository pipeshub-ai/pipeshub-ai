'use client';

import React, { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Badge, Box, Button, Card, Flex, Grid, Link as RadixLink, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { engineName } from '../../ai-accounts/access-copy';
import { ENGINES_GUIDE_URL, engineCards, type EngineCard, type EngineCardState } from '../../ai-accounts/engine-setup';
import type { CodingEngineView } from '../../ai-accounts/types';
import { setupCheckName } from './engine-setup-checklist';

const BADGE: Readonly<Record<EngineCardState, { color: 'green' | 'amber' | 'gray'; key: string }>> = {
  ready: { color: 'green', key: 'aiAccounts.codingEngine.cards.ready' },
  needs_setup: { color: 'amber', key: 'aiAccounts.codingEngine.cards.needsSetup' },
  off_for_org: { color: 'gray', key: 'aiAccounts.codingEngine.cards.offForOrg' },
};

/**
 * One card per engine the org allows, each in one state: Ready, Needs setup (naming the checks) or Off for your org.
 * Engines that can never run on this server (an ACP engine without a signed profile) sit in a collapsed group.
 */
export function EngineCards({ view }: { view: CodingEngineView }) {
  const { t } = useTranslation();
  const [showUnavailable, setShowUnavailable] = useState(false);
  const { cards, unavailable } = engineCards(view);
  if (cards.length === 0 && unavailable.length === 0) return null;
  return (
    <Flex direction="column" gap="2" data-testid="engine-cards">
      <Text size="2" weight="bold">
        {t('aiAccounts.codingEngine.cards.title')}
      </Text>
      <Grid columns={{ initial: '1', sm: '2', md: '3' }} gap="2" style={{ maxWidth: 960 }}>
        {cards.map((card) => (
          <EngineCardView key={card.kind} card={card} />
        ))}
      </Grid>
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
          {showUnavailable && (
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
          )}
        </Box>
      )}
    </Flex>
  );
}

function EngineCardView({ card }: { card: EngineCard }) {
  const { t } = useTranslation();
  const badge = BADGE[card.state];
  return (
    <Card size="1" data-testid={`engine-card-${card.kind}`} data-state={card.state}>
      <Flex direction="column" gap="1">
        <Flex align="center" justify="between" gap="2">
          <Text size="2" weight="medium">
            {engineName(card.kind)}
          </Text>
          <Badge color={badge.color} variant="soft">
            {t(badge.key)}
          </Badge>
        </Flex>
        {card.version && (
          <Text size="1" color="gray">
            {t('aiAccounts.codingEngine.cards.version', { version: card.version })}
          </Text>
        )}
        {card.state === 'needs_setup' && card.checks.length > 0 && (
          <Text size="1" style={{ color: 'var(--slate-11)' }}>
            {t('aiAccounts.codingEngine.cards.needs', { checks: card.checks.map(setupCheckName).join(', ') })}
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
    </Card>
  );
}
