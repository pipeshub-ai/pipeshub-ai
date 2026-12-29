'use client';

import { Flex, SegmentedControl } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';

export type GridOrList = 'grid' | 'list';

const VIEWS = [
  { value: 'grid', icon: 'grid_on', label: 'artifacts.gridView' },
  { value: 'list', icon: 'view_list', label: 'artifacts.listView' },
] as const;

/** Cards or rows, as tall as the small buttons beside it. */
export function ViewToggle({ value, onChange }: { value: GridOrList; onChange: (value: GridOrList) => void }) {
  const { t } = useTranslation();
  return (
    <SegmentedControl.Root
      size="1"
      data-icon-only=""
      value={value}
      onValueChange={(next) => onChange(next as GridOrList)}
      style={{ height: 'var(--control-sm)' }}
    >
      {VIEWS.map((view) => (
        <SegmentedControl.Item key={view.value} value={view.value} aria-label={t(view.label)} title={t(view.label)}>
          <Flex align="center" justify="center">
            <MaterialIcon name={view.icon} size={16} />
          </Flex>
        </SegmentedControl.Item>
      ))}
    </SegmentedControl.Root>
  );
}
