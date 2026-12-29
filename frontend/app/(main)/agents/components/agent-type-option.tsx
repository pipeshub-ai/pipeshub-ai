import type { ReactNode } from 'react';
import { Flex, RadioGroup, Text } from '@radix-ui/themes';
import { IconTile } from '@/app/components/ui/icon-tile';

/** One kind of agent in the create dialog: the whole card is the radio's label. */
export function AgentTypeOption({
  value,
  selected,
  disabled,
  icon,
  title,
  description,
  note,
  mark,
}: {
  value: string;
  selected: boolean;
  disabled?: boolean;
  icon: string;
  title: string;
  description: string;
  /** Why it cannot be chosen. */
  note?: string | null;
  /** Shown beside the title, such as a lock. */
  mark?: ReactNode;
}) {
  return (
    <label
      className={disabled ? 'card' : 'card interactive'}
      data-padding="sm"
      data-selected={selected || undefined}
      style={{ display: 'flex', alignItems: 'flex-start', gap: 'var(--space-3)' }}
    >
      <RadioGroup.Item value={value} disabled={disabled} style={{ marginTop: 2, flexShrink: 0 }} />
      <IconTile icon={icon} tone={selected ? 'accent' : 'neutral'} />
      <Flex direction="column" gap="1" style={{ flex: 1, minWidth: 0 }}>
        <Flex align="center" gap="2">
          <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
            {title}
          </Text>
          {mark}
        </Flex>
        <Text size="1" style={{ color: 'var(--text-secondary)' }}>
          {description}
        </Text>
        {note && (
          <Text size="1" style={{ color: 'var(--text-secondary)' }}>
            {note}
          </Text>
        )}
      </Flex>
    </label>
  );
}
