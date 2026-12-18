'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Button, Checkbox, Flex, Text } from '@radix-ui/themes';
import { Spinner } from '@/app/components/ui/spinner';

export interface OptionRowProps {
  id: string;
  label: string;
  description?: string;
  icon?: React.ReactNode;
  checked: boolean;
  disabled?: boolean;
  active: boolean;
  onToggle: () => void;
  onHover: () => void;
}

/** One tickable row of a list. The field keeps focus: a click ticks the row without taking it. */
export function OptionRow({ id, label, description, icon, checked, disabled, active, onToggle, onHover }: OptionRowProps) {
  return (
    <Flex
      id={id}
      role="option"
      aria-selected={checked}
      aria-disabled={disabled || undefined}
      align="center"
      gap="2"
      className="touch-hit"
      data-active={active || undefined}
      onMouseDown={(e) => e.preventDefault()}
      onClick={disabled ? undefined : onToggle}
      onMouseMove={disabled ? undefined : onHover}
      style={{
        padding: 'var(--space-1) var(--space-2)',
        borderRadius: 'var(--radius-2)',
        cursor: disabled ? 'default' : 'pointer',
        backgroundColor: active ? 'var(--gray-a3)' : undefined,
        minWidth: 0,
      }}
    >
      <Checkbox checked={checked} disabled={disabled} tabIndex={-1} aria-hidden style={{ pointerEvents: 'none' }} />
      {icon}
      <Text size="2" truncate style={{ minWidth: 0 }}>
        {label}
      </Text>
      {description ? (
        <Text size="1" color="gray" truncate style={{ marginInlineStart: 'auto', minWidth: 0 }}>
          {description}
        </Text>
      ) : null}
    </Flex>
  );
}

/** A "Show all in Author" row at the end of a group of hits: it opens that kind's own view. */
export function ShowAllRow({ id, label, active, onOpen, onHover }: { id: string; label: string; active: boolean; onOpen: () => void; onHover: () => void }) {
  return (
    <Flex
      id={id}
      role="option"
      aria-selected={false}
      align="center"
      className="touch-hit"
      data-active={active || undefined}
      onMouseDown={(e) => e.preventDefault()}
      onClick={onOpen}
      onMouseMove={onHover}
      style={{
        // In line with the names above it: past the checkbox and the person's mark.
        padding: 'var(--space-1) var(--space-2) var(--space-1) calc(var(--space-2) + var(--space-4) + var(--space-2) + var(--space-5) + var(--space-2))',
        borderRadius: 'var(--radius-2)',
        cursor: 'pointer',
        backgroundColor: active ? 'var(--gray-a3)' : undefined,
      }}
    >
      <Text size="1" color="gray">
        {label}
      </Text>
    </Flex>
  );
}

export function Group({
  label,
  id,
  describedBy,
  children,
}: {
  label: string;
  id: string;
  describedBy?: string;
  children: React.ReactNode;
}) {
  return (
    <Box role="group" aria-labelledby={id} aria-describedby={describedBy}>
      <Text id={id} as="p" size="1" weight="medium" color="gray" style={{ padding: 'var(--space-1) var(--space-2)' }}>
        {label}
      </Text>
      {children}
    </Box>
  );
}

export function Loading() {
  const { t } = useTranslation();
  return (
    <Flex align="center" gap="2" style={{ padding: 'var(--space-1) var(--space-2)' }}>
      <span aria-hidden style={{ display: 'inline-flex' }}>
        <Spinner size={14} />
      </span>
      <Text size="2" color="gray" aria-live="polite">
        {t('common.loading')}
      </Text>
    </Flex>
  );
}

/** A line said in place of rows: no match, one letter, or a failed lookup (with a button that asks again). */
export function Message({ children, onRetry }: { children: React.ReactNode; onRetry?: () => void }) {
  const { t } = useTranslation();
  return (
    <Flex align="center" gap="2" wrap="wrap" style={{ padding: 'var(--space-1) var(--space-2)' }}>
      <Text as="p" size="2" color="gray" aria-live="polite">
        {children}
      </Text>
      {onRetry ? (
        <Button type="button" size="1" variant="ghost" color="gray" onMouseDown={(e) => e.preventDefault()} onClick={onRetry} style={{ cursor: 'pointer' }}>
          {t('chat.composerFilters.tryAgain')}
        </Button>
      ) : null}
    </Flex>
  );
}
