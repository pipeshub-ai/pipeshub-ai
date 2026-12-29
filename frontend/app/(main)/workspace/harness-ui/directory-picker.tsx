'use client';

import React, { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Text, TextField } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { Badge } from '@/app/components/ui/badge';
import { IconButton } from '@/app/components/ui/icon-button';
import type { DirectoryOption } from '../approvals/types';
import { failureText } from '../ai-accounts/failure-text';

/**
 * Search the org's agents, groups or users and pick one. It sits in wide pages and in the agent builder's 340 px card,
 * so the field and its button share a line only when both fit, and a long name or email wraps inside its button.
 */
export function DirectoryPicker({
  label,
  search,
  exclude,
  onPick,
}: {
  label: string;
  search: (query: string) => Promise<DirectoryOption[]>;
  exclude: string[];
  onPick: (option: DirectoryOption) => void;
}) {
  const { t } = useTranslation();
  const [query, setQuery] = useState('');
  const [results, setResults] = useState<DirectoryOption[] | null>(null);
  // The server's reason for a failed search, else the picker's own copy.
  const [failed, setFailed] = useState<string | null>(null);
  const run = async () => {
    setFailed(null);
    try {
      setResults(await search(query.trim()));
    } catch (caught) {
      setResults(null);
      setFailed(failureText(t, caught, t('approvals.policy.searchFailed')));
    }
  };
  const shown = (results ?? []).filter((option) => !exclude.includes(option.id));
  return (
    <Flex direction="column" gap="2">
      <Flex gap="2" align="center" wrap="wrap">
        <TextField.Root
          aria-label={label}
          placeholder={t('approvals.policy.searchPlaceholder')}
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === 'Enter') void run();
          }}
          style={{ flex: '1 1 16rem', minWidth: 0 }}
        />
        <Button intent="accent" type="button" onClick={() => void run()}>
          {t('approvals.policy.search')}
        </Button>
      </Flex>
      {failed !== null && (
        <Text size="1" role="alert" style={{ color: 'var(--red-11)' }}>
          {failed}
        </Text>
      )}
      {results !== null && shown.length === 0 && failed === null && (
        <Text size="1" style={{ color: 'var(--text-secondary)' }}>
          {t('approvals.policy.noResults')}
        </Text>
      )}
      {shown.length > 0 && (
        <Flex gap="2" wrap="wrap" role="list" aria-label={t('approvals.policy.results', { label })}>
          {shown.map((option) => (
            <Button
              intent="secondary"
              size="sm"
              icon="add"
              key={option.id}
              type="button"
              role="listitem"
              aria-label={t('approvals.policy.addNamed', { name: option.name })}
              onClick={() => onPick(option)}
              style={{ maxWidth: '100%', height: 'auto', minHeight: 32, whiteSpace: 'normal', overflowWrap: 'anywhere', textAlign: 'start' }}
            >
              {option.name}
              {option.detail ? ` · ${option.detail}` : ''}
            </Button>
          ))}
        </Flex>
      )}
    </Flex>
  );
}

export function DirectoryChips({
  ids,
  names,
  label,
  onRemove,
}: {
  ids: string[];
  names: Record<string, string>;
  label: string;
  onRemove: (id: string) => void;
}) {
  const { t } = useTranslation();
  if (ids.length === 0) {
    return (
      <Text size="2" style={{ color: 'var(--text-secondary)' }}>
        {t('approvals.policy.none')}
      </Text>
    );
  }
  return (
    <Flex gap="2" wrap="wrap" role="list" aria-label={label}>
      {ids.map((id) => (
        <Badge tone="accent" size="md" key={id} role="listitem">
          {names[id] ?? id}
          <IconButton
            intent="link"
            icon="close"
            type="button"
            aria-label={t('approvals.policy.removeNamed', { name: names[id] ?? id })}
            onClick={() => onRemove(id)}
           />
        </Badge>
      ))}
    </Flex>
  );
}
