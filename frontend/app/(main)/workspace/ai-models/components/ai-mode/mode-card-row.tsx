'use client';

import React, { useMemo, useState } from 'react';
import { Badge, Box, Button, Callout, Flex, Grid, Heading, Link, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { SrLabel, TextLine } from '@/app/components/data-display/page-skeletons';
import { loadFailureText } from '@/app/(main)/workspace/components/load-failure-text';
import { revalidateSwrNamespace, SWR_NS } from '@/lib/api/swr-cache';
import { configuredModelNames } from '../../configured-models';
import {
  isPrivateAiMode,
  type AiModeApplyOutcome,
  type AiModeCardState,
  type AiModeOverrides,
  type AiModeStatus,
} from '../../ai-mode-types';
import { overridesForMode, shownOverrideSpecs, type AiModeOverrideSpec } from '../../ai-mode-contract';
import {
  aiModeDescription,
  aiModeName,
  aiModeReasonTerm,
  aiModeSourceTerm,
  aiModeStateTerm,
} from '../../ai-mode-i18n';
import { AiModeRawId } from './ai-mode-term';
import { ModeDiffDialog } from './mode-diff-dialog';
import { ModeAdvancedDrawer } from './mode-advanced-drawer';

const NO_OVERRIDES: AiModeOverrides = {};

/** A reason the workspace admin cannot fix on this page: where the docs say who can, and how. */
const REASON_DOCS: Readonly<Record<string, string>> = {
  BELOW_DEPLOYMENT_FLOOR: 'https://docs.pipeshub.com/ai-models/ai-modes#holding-a-deployment-to-a-private-mode',
};

const STATE_COLOR: Record<AiModeCardState, 'jade' | 'gray' | 'amber' | 'red'> = {
  current: 'jade',
  available: 'gray',
  blocked: 'amber',
  locked: 'gray',
  unknown: 'gray',
  hidden: 'gray',
  unavailable: 'gray',
};

/** Only these can be picked; every other state, known or not, is shown but not offered. */
const CHOOSABLE: readonly AiModeCardState[] = ['available'];

export interface ModeCardRowProps {
  status: AiModeStatus | null;
  loading: boolean;
  error: unknown;
  onReload: () => void;
  /** The `models` object of `GET /ai-models`, as sent: only its model lists are read. */
  configuredModels?: unknown;
  overrideSpecs: readonly AiModeOverrideSpec[];
  /** The job finished: re-read the mode and the models it may have re-pointed. */
  onApplied?: (outcome: Extract<AiModeApplyOutcome, { kind: 'done' }>) => void;
  /** Hides the Advanced drawer (onboarding offers the presets only). */
  hideAdvanced?: boolean;
}

export function ModeCardRow({
  status,
  loading,
  error,
  onReload,
  configuredModels,
  overrideSpecs,
  onApplied,
  hideAdvanced = false,
}: ModeCardRowProps) {
  const { t } = useTranslation();
  const [target, setTarget] = useState<{ mode: string; overrides: AiModeOverrides } | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const modelNames = useMemo(() => configuredModelNames(configuredModels), [configuredModels]);

  if (!status) {
    if (loading) {
      return (
        // The lines every deployment shows; the mode cards depend on the answer, so none are promised here.
        <Box mb="4" role="status" aria-busy="true" style={{ position: 'relative' }}>
          <SrLabel label={t('workspace.aiModels.aiMode.loading')} />
          <Heading as="h3" size="3" mb="2">{t('workspace.aiModels.aiMode.title')}</Heading>
          <TextLine width={220} lh={20} />
          <Box mt="2"><TextLine width="45%" lh={16} delay={70} /></Box>
        </Box>
      );
    }
    if (!error) return null;
    return (
      <Callout.Root color="red" size="1" role="alert">
        <Callout.Icon><MaterialIcon name="error_outline" size={16} /></Callout.Icon>
        <Callout.Text>
          {loadFailureText(t('workspace.aiModels.aiMode.loadFailed'), error)}{' '}
          <Button type="button" size="1" variant="ghost" onClick={onReload}>
            {t('workspace.aiModels.aiMode.retry')}
          </Button>
        </Callout.Text>
      </Callout.Root>
    );
  }

  const effective = status.effective;
  const storedMode = status.stored?.mode ?? effective.mode;
  const storedOverrides = status.stored?.overrides ?? NO_OVERRIDES;
  // No entry point to a drawer that would list nothing (every setting planned, or none applies).
  const showAdvanced =
    status.privateModesAvailable && !hideAdvanced && shownOverrideSpecs(overrideSpecs, storedMode).length > 0;
  const sourceTerm = aiModeSourceTerm(t, effective.source, effective.rawSource);
  const visibleCards = status.privateModesAvailable ? status.cards.filter((card) => card.state !== 'hidden') : [];
  const notes: string[] = [];
  if (effective.degraded) notes.push(t('workspace.aiModels.aiMode.degraded'));
  if (effective.clampedFrom) notes.push(t('workspace.aiModels.aiMode.clampedFrom', { mode: aiModeName(t, effective.clampedFrom) }));
  if (status.deploymentFloor) notes.push(t('workspace.aiModels.aiMode.floor', { mode: aiModeName(t, status.deploymentFloor) }));

  const effectiveLine = (
    <Flex align="center" gap="2" wrap="wrap" data-testid="ai-mode-effective">
      <Text size="2">{t('workspace.aiModels.aiMode.effective', { mode: aiModeName(t, effective.mode) })}</Text>
      {effective.source !== 'stored' ? (
        <>
          <Badge size="1" color="gray" variant="soft">{sourceTerm.text}</Badge>
          <AiModeRawId term={sourceTerm} />
        </>
      ) : null}
      {effective.degraded ? (
        <Badge size="1" color="amber" variant="soft">{t('workspace.aiModels.aiMode.degradedBadge')}</Badge>
      ) : null}
      {status.custom ? <Badge size="1" color="amber" variant="soft">{t('workspace.aiModels.aiMode.custom')}</Badge> : null}
    </Flex>
  );

  return (
    <Box mb="4" data-testid="ai-mode-section">
      <Flex align="center" justify="between" gap="2" wrap="wrap" mb="2">
        <Heading as="h3" size="3">{t('workspace.aiModels.aiMode.title')}</Heading>
        {showAdvanced ? (
          <Button type="button" size="1" variant="soft" color="gray" onClick={() => setDrawerOpen(true)}>
            <MaterialIcon name="tune" size={14} />
            {t('workspace.aiModels.aiMode.advanced')}
          </Button>
        ) : null}
      </Flex>

      {effectiveLine}
      {notes.map((note) => (
        <Text key={note} as="p" size="1" color="amber" mt="1">{note}</Text>
      ))}

      {visibleCards.length > 0 ? (
        <Grid columns={{ initial: '1', sm: '2', lg: '4' }} gap="3" mt="3">
          {visibleCards.map((card) => {
            const choosable = CHOOSABLE.includes(card.state);
            const stateTerm = aiModeStateTerm(t, card.state, card.rawState);
            const isPrivate = isPrivateAiMode(card.mode);
            return (
              <Flex
                key={card.mode}
                direction="column"
                gap="2"
                p="3"
                data-testid={`ai-mode-card-${card.mode}`}
                style={{
                  border: `1px solid ${card.state === 'current' ? 'var(--accent-8)' : 'var(--gray-5)'}`,
                  borderRadius: 'var(--radius-3)',
                  backgroundColor: 'var(--gray-1)',
                }}
              >
                <Flex align="center" justify="between" gap="2" wrap="wrap">
                  <Text size="2" weight="bold">{aiModeName(t, card.mode)}</Text>
                  <Flex align="center" gap="1">
                    <Badge size="1" color={STATE_COLOR[card.state]} variant="soft">{stateTerm.text}</Badge>
                    <AiModeRawId term={stateTerm} />
                  </Flex>
                </Flex>
                <Text size="1" color="gray">{aiModeDescription(t, card.mode)}</Text>
                {isPrivate ? <Text size="1">{t('workspace.aiModels.aiMode.privateGuarantee')}</Text> : null}
                {card.reasons.length > 0 ? (
                  <Flex direction="column" gap="1" asChild>
                    <ul style={{ margin: 0, paddingLeft: 'var(--space-4)' }}>
                      {card.reasons.map((reason) => {
                        const term = aiModeReasonTerm(t, reason);
                        return (
                          <li key={reason}>
                            <Flex align="center" gap="1" wrap="wrap">
                              {/* A card that can be chosen has nothing blocking it: its reasons are advice. */}
                              <Text size="1" color={choosable ? 'gray' : 'amber'}>{term.text}</Text>
                              <AiModeRawId term={term} />
                              {REASON_DOCS[reason] ? (
                                <Link size="1" href={REASON_DOCS[reason]} target="_blank" rel="noopener noreferrer">
                                  {t('workspace.aiModels.aiMode.howToChange')}
                                </Link>
                              ) : null}
                            </Flex>
                          </li>
                        );
                      })}
                    </ul>
                  </Flex>
                ) : null}
                {choosable ? (
                  <Box mt="auto">
                    <Button
                      type="button"
                      size="2"
                      variant="soft"
                      style={{ minHeight: 44 }}
                      onClick={() =>
                        setTarget({ mode: card.mode, overrides: overridesForMode(overrideSpecs, card.mode, storedOverrides) })
                      }
                    >
                      {t('workspace.aiModels.aiMode.use')}
                    </Button>
                  </Box>
                ) : null}
              </Flex>
            );
          })}
        </Grid>
      ) : null}

      <Text as="p" size="1" color="gray" mt="2">{t('workspace.aiModels.aiMode.propagation')}</Text>

      {showAdvanced ? (
        <ModeAdvancedDrawer
          open={drawerOpen}
          mode={storedMode}
          specs={overrideSpecs}
          storedOverrides={storedOverrides}
          custom={status.custom}
          onClose={() => setDrawerOpen(false)}
          onReview={(overrides) => {
            setDrawerOpen(false);
            setTarget({ mode: storedMode, overrides });
          }}
        />
      ) : null}

      <ModeDiffDialog
        open={target !== null}
        mode={target?.mode ?? storedMode}
        overrides={target?.overrides ?? NO_OVERRIDES}
        contractVersion={status.contractVersion}
        modelNames={modelNames}
        onClose={() => setTarget(null)}
        onApplied={(outcome) => {
          // Every view of the model settings (mode, models, roles): a save confirmed after a lost stream lands after
          // the refresh the stream's end already asked for.
          revalidateSwrNamespace(SWR_NS.aiModelConfig);
          onReload();
          onApplied?.(outcome);
        }}
        onStale={onReload}
      />
    </Box>
  );
}
