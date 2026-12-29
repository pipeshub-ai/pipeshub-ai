'use client';

import { Flex } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { pressable } from '@/app/components/ui/pressable';
import { Spinner } from '@/app/components/ui/spinner';

interface TreeChevronProps {
  /** The row it belongs to, for its accessible name. */
  name: string;
  /** Says something else than "Expand <name>". */
  label?: string;
  open: boolean;
  /** The children are on their way: a spinner takes the arrow's place. */
  loading?: boolean;
  /** Left out for a row without children: only its room is kept, so the names line up. */
  onToggle?: () => void;
  color?: string;
}

/** Opens and closes a tree row's children; the arrow turns as it does. */
export function TreeChevron({ name, label, open, loading, onToggle, color = 'var(--text-secondary)' }: TreeChevronProps) {
  const { t } = useTranslation();
  if (!onToggle) return <span aria-hidden style={{ width: 16, flexShrink: 0 }} />;
  return (
    <Flex
      align="center"
      justify="center"
      className="focus-ring-inset"
      {...pressable((e) => {
        e.stopPropagation();
        onToggle();
      })}
      aria-expanded={open}
      aria-label={label ?? `${t(open ? 'common.collapse' : 'common.expand')} ${name}`}
      style={{ width: 16, height: 24, flexShrink: 0, cursor: 'pointer', borderRadius: 'var(--radius-1)' }}
    >
      {loading ? (
        <Spinner size={12} color={color} />
      ) : (
        <MaterialIcon name="chevron_right" className="disclosure-chevron" size={16} color={color} />
      )}
    </Flex>
  );
}
