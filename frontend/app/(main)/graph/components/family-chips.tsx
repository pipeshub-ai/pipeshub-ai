'use client';

import { Button, Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { KIND_COLOUR } from '../engine/colours';
import { FAMILIES, FAMILY_HUE, familyLabelKey, type Family } from '../model/families';
import type { Group } from '../model/graph-model';

export interface FamilyChipsProps {
  /** Families shown now. */
  enabled: readonly Family[];
  /** The centre's groups: what each chip counts. */
  groups: readonly Group[];
  disabled?: boolean;
  onToggle: (family: Family) => void;
}

/** How many links of a family the centre has, in the groups shown: exact, or "10+" when any group is a lower bound. */
export function familyCount(groups: readonly Group[], family: Family): { n: number; exact: boolean } | null {
  const mine = groups.filter((g) => g.family === family);
  if (mine.length === 0) return null;
  return { n: mine.reduce((sum, g) => sum + g.total, 0), exact: mine.every((g) => g.exact) };
}

const swatch = (hue: string, dashed = false) => (
  <span
    aria-hidden="true"
    style={{ display: 'inline-block', width: 18, borderTop: `3px ${dashed ? 'dashed' : 'solid'} var(--${hue}-10)`, verticalAlign: 'middle' }}
  />
);

const dot = (colour: string, square = false) => (
  <span aria-hidden="true" style={{ display: 'inline-block', width: 10, height: 10, borderRadius: square ? 3 : '50%', border: `2px solid ${colour}`, marginRight: 4 }} />
);

/**
 * The legend is the filter: one chip per kind of link, in the colour its lines are drawn in, with how many the
 * centre has. Pressing a chip shows or hides that kind; the last one shown cannot be hidden.
 */
export function FamilyChips({ enabled, groups, disabled = false, onToggle }: FamilyChipsProps) {
  const { t, i18n } = useTranslation();
  const fmt = (n: number) => n.toLocaleString(i18n.language);
  return (
    <Flex gap="2" align="center" wrap="wrap" role="group" aria-label={t('graph.ui.familiesLabel')}>
      {FAMILIES.map((family) => {
        const on = enabled.includes(family);
        const count = on ? familyCount(groups, family) : null;
        return (
          <Button
            key={family}
            size="2"
            variant={on ? 'soft' : 'outline'}
            color="gray"
            highContrast={on}
            aria-pressed={on}
            disabled={disabled || (on && enabled.length === 1)}
            onClick={() => onToggle(family)}
            style={{ borderRadius: 999 }}
          >
            {swatch(on ? FAMILY_HUE[family] : 'gray')}
            {t(familyLabelKey(family))}
            {count ? (
              <Text size="1" color="gray" style={{ fontVariantNumeric: 'tabular-nums' }}>
                {count.exact ? fmt(count.n) : t('graph.ui.countAtLeast', { n: fmt(count.n) })}
              </Text>
            ) : null}
          </Button>
        );
      })}
      <Flex gap="3" align="center" wrap="wrap" ml="1">
        <Text size="1" color="gray">{dot(KIND_COLOUR.class, true)}{t('graph.ui.legend.classes')}</Text>
        <Text size="1" color="gray">{dot(KIND_COLOUR.function)}{t('graph.ui.legend.functions')}</Text>
        <Text size="1" color="gray">{swatch('gray', true)} {t('graph.ui.legendInferred')}</Text>
        <Text size="1" color="gray">{t('graph.ui.disclosure')}</Text>
      </Flex>
    </Flex>
  );
}
