'use client';

import React, { useId } from 'react';
import { Text } from '@radix-ui/themes';
import { IconTile } from '@/app/components/ui/icon-tile';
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
  provider.iconPath ? <ThemeableAssetIcon src={provider.iconPath} size={18} color="var(--text-primary)" /> : icon('memory');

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
          className="hover-row"
          onClick={c.onPick}
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: 'var(--space-3)',
            width: '100%',
            minHeight: 56,
            padding: 'var(--space-2)',
            borderTop: index ? '1px solid var(--border-subtle)' : 'none',
            font: 'inherit',
            textAlign: 'left',
          }}
        >
          <IconTile>{c.mark}</IconTile>
          <span style={{ flex: 1, minWidth: 0 }}>
            <Text as="span" size="2" weight="medium" style={{ display: 'block', color: 'var(--text-primary)' }}>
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
