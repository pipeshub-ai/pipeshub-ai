'use client';

import { useTranslation } from 'react-i18next';
import { RadioGroup } from 'radix-ui';
import { Box, Flex, Grid, Text } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { IconTile } from '@/app/components/ui/icon-tile';
import { Notice } from '@/app/components/ui/notice';
import { SUPPORT_AREA_META } from '../areas';
import { SUPPORT_AREA_KEYS, type SupportAreaKey } from '../types';

/** The line that describes the dialog while it shows this step. */
export const AREA_HINT_ID = 'support-area-hint';

export function AreaStep({
  selected,
  suggested,
  suggestionTime,
  onSelect,
}: {
  selected: SupportAreaKey | null;
  suggested: SupportAreaKey | null;
  suggestionTime: string | null;
  onSelect: (area: SupportAreaKey) => void;
}) {
  const { t } = useTranslation();

  return (
    <Flex direction="column" gap="4">
      <Flex direction="column" gap="1">
        <Text as="div" size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
          {t('support.areaStep.title')}
        </Text>
        <Text as="p" id={AREA_HINT_ID} size="2" style={{ margin: 0, color: 'var(--text-secondary)' }}>
          {t('support.areaStep.subtitle')}
        </Text>
      </Flex>
      {suggested && suggestionTime && (
        <Notice tone="info">
          {t('support.areaStep.suggestion', {
            area: t(`support.areas.${suggested}.label`),
            time: suggestionTime,
          })}
        </Notice>
      )}
      <RadioGroup.Root
        value={selected ?? ''}
        onValueChange={(value) => onSelect(value as SupportAreaKey)}
        aria-label={t('support.areaStep.title')}
        aria-required
      >
        {/* In two columns, equal rows keep every card the same height whether its hint takes one line or two. */}
        <Grid
          columns={{ initial: '1', sm: '2' }}
          rows={{ sm: `repeat(${Math.ceil(SUPPORT_AREA_KEYS.length / 2)}, 1fr)` }}
          gap="3"
        >
          {SUPPORT_AREA_KEYS.map((key) => {
            const isSelected = selected === key;
            return (
              <RadioGroup.Item
                key={key}
                value={key}
                className="card interactive"
                data-padding="sm"
                data-surface="raised"
                data-selected={isSelected || undefined}
                style={{
                  position: 'relative',
                  display: 'flex',
                  alignItems: 'flex-start',
                  gap: 'var(--space-3)',
                  width: '100%',
                  font: 'inherit',
                  textAlign: 'left',
                }}
              >
                <IconTile icon={SUPPORT_AREA_META[key].icon} tone="accent" />
                <Box style={{ flex: 1, minWidth: 0 }}>
                  <Text as="div" size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
                    {t(`support.areas.${key}.label`)}
                  </Text>
                  <Text as="div" size="1" style={{ color: 'var(--text-secondary)' }}>
                    {t(`support.areas.${key}.hint`)}
                  </Text>
                </Box>
                {suggested === key && (
                  // Sits on the card's top edge so it never squeezes the label.
                  <Badge tone="info" style={{ position: 'absolute', top: -9, right: 12, backgroundColor: 'var(--blue-3)' }}>
                    {t('support.areaStep.suggested')}
                  </Badge>
                )}
              </RadioGroup.Item>
            );
          })}
        </Grid>
      </RadioGroup.Root>
    </Flex>
  );
}
