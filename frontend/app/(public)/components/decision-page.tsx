'use client';

import React from 'react';
import { Flex, Grid, Heading, Text } from '@radix-ui/themes';
import { Card } from '@/app/components/ui/card';

export interface DecisionPageProps {
  title?: React.ReactNode;
  children: React.ReactNode;
  /** Refuse first, then allow; they share the card's width. */
  actions?: React.ReactNode;
}

/** A card in the middle of the page that asks a signed-in person for one decision: allow an app, link an account. */
export function DecisionPage({ title, children, actions }: DecisionPageProps) {
  return (
    // The body does not scroll, so this box is the scroll container: a fixed height, not a minimum.
    <Flex p="5" style={{ height: '100dvh', overflowY: 'auto', background: 'var(--surface-subtle)' }}>
      <Card padding="lg" className="enter" style={{ width: '100%', maxWidth: 520, margin: 'auto' }}>
        <Flex direction="column" gap="4">
          {title && (
            <Heading as="h1" size="5" weight="medium" style={{ textWrap: 'balance', overflowWrap: 'anywhere' }}>
              {title}
            </Heading>
          )}
          {children}
          {actions && (
            <Grid columns="2" gap="3">
              {actions}
            </Grid>
          )}
        </Flex>
      </Card>
    </Flex>
  );
}

/** What an app asks for, one line each. */
export function ScopeList({ scopes }: { scopes: { name: string; description?: string }[] }) {
  return (
    <Flex asChild direction="column" gap="1">
      <ul style={{ margin: 0, paddingInlineStart: 'var(--space-4)' }}>
        {scopes.map((scope) => (
          <Text key={scope.name} asChild size="2" style={{ color: 'var(--text-secondary)', overflowWrap: 'anywhere' }}>
            <li>
              {scope.name}
              {scope.description ? ` — ${scope.description}` : ''}
            </li>
          </Text>
        ))}
      </ul>
    </Flex>
  );
}
