'use client';

import { Badge, Button, Flex } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { FAMILIES, FAMILY_HUE, familyLabelKey, type Family } from '../model/families';
import type { Group } from '../model/graph-model';

export interface FamilyChipsProps {
  /** Families shown now. */
  enabled: readonly Family[];
  /** The centre's groups: what each chip counts. */
  groups: readonly Group[];
  disabled?: boolean;
  /** A phone: one row that scrolls sideways, smaller chips. */
  compact?: boolean;
  onToggle: (family: Family) => void;
}

/** How many links of a family the centre has, in the groups shown: exact, or "10+" when any group is a lower bound. */
export function familyCount(groups: readonly Group[], family: Family): { n: number; exact: boolean } | null {
  const mine = groups.filter((g) => g.family === family);
  if (mine.length === 0) return null;
  return { n: mine.reduce((sum, g) => sum + g.total, 0), exact: mine.every((g) => g.exact) };
}

const swatch = (hue: string) => (
  <span aria-hidden="true" style={{ display: 'inline-block', width: 16, flex: 'none', borderTop: `3px solid var(--${hue}-10)` }} />
);

/**
 * The legend is the filter: one toggle chip per kind of link, with a line swatch in the colour its lines are drawn in
 * and how many the centre has. Pressing a chip shows or hides that kind; the last one shown cannot be hidden.
 */
export function FamilyChips({ enabled, groups, disabled = false, compact = false, onToggle }: FamilyChipsProps) {
  const { t, i18n } = useTranslation();
  const fmt = (n: number) => n.toLocaleString(i18n.language);
  return (
    <Flex gap="1" align="center" wrap={compact ? 'nowrap' : 'wrap'} role="group" aria-label={t('graph.ui.familiesLabel')} style={compact ? { maxWidth: '100%', overflowX: 'auto', flexShrink: 0, paddingBottom: 2 } : undefined}>
      {FAMILIES.map((family) => {
        const on = enabled.includes(family);
        const count = on ? familyCount(groups, family) : null;
        return (
          <Button
            key={family}
            size={compact ? '1' : '2'}
            variant={on ? 'soft' : 'outline'}
            color="gray"
            highContrast={on}
            aria-pressed={on}
            disabled={disabled || (on && enabled.length === 1)}
            onClick={() => onToggle(family)}
            style={{ gap: 'var(--space-2)' }}
          >
            {swatch(on ? FAMILY_HUE[family] : 'gray')}
            {t(familyLabelKey(family))}
            {count ? (
              <Badge size="1" variant="soft" color="gray" style={{ fontVariantNumeric: 'tabular-nums' }}>
                {count.exact ? fmt(count.n) : t('graph.ui.countAtLeast', { n: fmt(count.n) })}
              </Badge>
            ) : null}
          </Button>
        );
      })}
    </Flex>
  );
}
