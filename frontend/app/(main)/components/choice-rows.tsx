'use client';

import React, { useId } from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ThemeableAssetIcon } from '@/app/components/ui/themeable-asset-icon';
import type { AIModelProvider } from '@/app/(main)/workspace/ai-models/types';

export interface Choice {
  id: string;
  label: string;
  description?: string;
  mark: React.ReactNode;
  onPick: () => void;
}

export const icon = (name: string) => <MaterialIcon name={name} size={18} color="var(--accent-11)" />;

export const logo = (provider: AIModelProvider) =>
  provider.iconPath ? <ThemeableAssetIcon src={provider.iconPath} size={18} color="var(--slate-12)" /> : icon('memory');

// The system-provided embedding model first, as onboarding lists it.
export function defaultFirst(providers: AIModelProvider[]): AIModelProvider[] {
  return [...providers].sort((a, b) => Number(b.providerId === 'default') - Number(a.providerId === 'default'));
}

/** One choice per row: mark, name, a line about it and, if `numbered`, the digit that picks it. */
export function ChoiceRows({ rows, numbered = false }: { rows: Choice[]; numbered?: boolean }) {
  const idPrefix = useId();
  return (
    <>
      {rows.map((c, index) => (
        <button
          key={c.id}
          type="button"
          aria-label={c.label}
          aria-describedby={c.description ? `${idPrefix}-${c.id}` : undefined}
          onClick={c.onPick}
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: 'var(--space-3)',
            width: '100%',
            minHeight: 56,
            padding: 'var(--space-2) 0',
            border: 'none',
            borderTop: index ? '1px solid var(--olive-4)' : 'none',
            background: 'transparent',
            cursor: 'pointer',
            textAlign: 'left',
          }}
        >
          <Flex
            align="center"
            justify="center"
            style={{ width: 32, height: 32, flexShrink: 0, borderRadius: 'var(--radius-2)', background: 'var(--olive-3)' }}
          >
            {c.mark}
          </Flex>
          <span style={{ flex: 1, minWidth: 0 }}>
            <Text as="span" size="2" weight="medium" style={{ display: 'block', color: 'var(--slate-12)' }}>
              {c.label}
            </Text>
            {c.description && (
              <Text as="span" id={`${idPrefix}-${c.id}`} size="1" color="gray" truncate style={{ display: 'block' }}>
                {c.description}
              </Text>
            )}
          </span>
          {numbered && index < 9 && (
            <Text as="span" size="1" color="gray" aria-hidden>
              {index + 1}
            </Text>
          )}
        </button>
      ))}
    </>
  );
}
