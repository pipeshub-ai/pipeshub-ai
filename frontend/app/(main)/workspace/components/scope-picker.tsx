'use client';

import React from 'react';
import { Checkbox, Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { Button } from '@/app/components/ui/button';
import { Card } from '@/app/components/ui/card';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { Notice } from '@/app/components/ui/notice';

export interface PickerScope {
  name: string;
  description: string;
  requiresUserConsent?: boolean;
}

export interface ScopePickerProps {
  heading: string;
  /** Under the heading, such as how many are chosen. */
  summary?: string;
  /** Shown while the list is there and nothing in it is chosen. */
  emptyWarning?: string;
  groups: [category: string, scopes: PickerScope[]][];
  selected: ReadonlySet<string>;
  onChange: (next: Set<string>) => void;
  loading?: boolean;
  loadingLabel: string;
  error?: string | null;
  onRetry?: () => void;
}

/** Chooses what a token or an app may do: scopes in cards by category, with one checkbox per card and one button for all. */
export function ScopePicker({
  heading,
  summary,
  emptyWarning,
  groups,
  selected,
  onChange,
  loading = false,
  loadingLabel,
  error,
  onRetry,
}: ScopePickerProps) {
  const { t } = useTranslation();
  const allNames = groups.flatMap(([, scopes]) => scopes.map((s) => s.name));
  // By membership: a reload can swap a scope for another and leave the counts equal.
  const allSelected = allNames.length > 0 && allNames.every((name) => selected.has(name));

  const set = (names: string[], checked: boolean) => {
    const next = new Set(selected);
    names.forEach((name) => (checked ? next.add(name) : next.delete(name)));
    onChange(next);
  };

  return (
    <Flex direction="column" gap="3">
      <Flex align="start" justify="between" gap="3" wrap="wrap">
        <Flex direction="column" gap="1" style={{ minWidth: 0, flex: '1 1 220px' }}>
          <Text size="3" weight="medium" style={{ color: 'var(--text-primary)' }}>
            {heading}
          </Text>
          {summary && (
            <Text size="2" className="figures" style={{ color: 'var(--text-secondary)' }}>
              {summary}
            </Text>
          )}
          {emptyWarning && allNames.length > 0 && !allNames.some((name) => selected.has(name)) && (
            <Text size="2" style={{ color: 'var(--amber-11)' }}>
              {emptyWarning}
            </Text>
          )}
        </Flex>
        <Button
          intent="secondary"
          type="button"
          disabled={allNames.length === 0 || loading}
          onClick={() => onChange(new Set(allSelected ? [] : allNames))}
        >
          {allSelected ? t('workspace.oauth2.create.clearAllScopes') : t('workspace.oauth2.create.selectAllScopes')}
        </Button>
      </Flex>

      {loading && <ListSkeleton variant="two-line" count={4} statusLabel={loadingLabel} />}

      {error && !loading && (
        <Notice
          tone="danger"
          role="alert"
          action={
            onRetry && (
              <Button intent="secondary" size="sm" type="button" onClick={onRetry}>
                {t('workspace.oauth2.create.scopesRetry')}
              </Button>
            )
          }
        >
          {error}
        </Notice>
      )}

      {!loading && !error && groups.length > 0 && (
        <Flex direction="column" gap="3" className="enter-fade">
          {groups.map(([category, scopes]) => {
            const names = scopes.map((s) => s.name);
            const chosen = names.filter((name) => selected.has(name)).length;
            return (
              <Card key={category} padding="sm" surface="subtle">
                <Flex align="center" justify="between" gap="3">
                  <Text as="label" size="2" weight="medium" style={{ cursor: 'pointer', minWidth: 0 }}>
                    <Flex align="center" gap="2" px="2">
                      <Checkbox
                        checked={chosen === names.length ? true : chosen === 0 ? false : 'indeterminate'}
                        onCheckedChange={(checked) => set(names, checked === true)}
                      />
                      {category}
                    </Flex>
                  </Text>
                  <Text size="1" className="figures" style={{ color: 'var(--text-secondary)', flexShrink: 0 }}>
                    {chosen}/{names.length}
                  </Text>
                </Flex>
                <Flex direction="column" mt="2">
                  {scopes.map((scope) => (
                    <Flex key={scope.name} asChild align="start" gap="2" p="2" style={{ borderRadius: 'var(--radius-2)' }}>
                      <label className="hover-row">
                        <Checkbox
                          mt="1"
                          checked={selected.has(scope.name)}
                          onCheckedChange={(checked) => set([scope.name], checked === true)}
                        />
                        <Flex direction="column" gap="1" style={{ minWidth: 0 }}>
                          <Text size="2" weight="medium" style={{ fontFamily: 'var(--code-font-family)', overflowWrap: 'anywhere' }}>
                            {scope.name}
                          </Text>
                          <Text size="2" style={{ color: 'var(--text-secondary)' }}>
                            {scope.description}
                          </Text>
                          {scope.requiresUserConsent && (
                            <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                              {t('workspace.oauth2.create.requiresConsent')}
                            </Text>
                          )}
                        </Flex>
                      </label>
                    </Flex>
                  ))}
                </Flex>
              </Card>
            );
          })}
        </Flex>
      )}
    </Flex>
  );
}
