'use client';

import { useState } from 'react';
import { Button, Flex, Text, TextField } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';

export interface KnowledgeHit {
  id: string;
  label?: string;
  kind?: string;
}

/** Shown only before a knowledge picture is open. */
export function KnowledgeStart(props: {
  onOpen: (id: string) => void;
  onSearch: (query: string) => Promise<KnowledgeHit[]>;
}) {
  const { t } = useTranslation();
  const [query, setQuery] = useState('');
  const [hits, setHits] = useState<KnowledgeHit[]>([]);
  const [phase, setPhase] = useState<'idle' | 'wait' | 'empty' | 'error'>('idle');

  const run = async () => {
    setPhase('wait');
    try {
      const found = await props.onSearch(query.trim());
      setHits(found);
      setPhase(found.length === 0 ? 'empty' : 'idle');
    } catch {
      setHits([]);
      setPhase('error');
    }
  };

  return (
    <Flex direction="column" gap="3" role="search">
      <Text size="2" color="gray">
        {t('graph.knowledge.lead', { defaultValue: 'Start from yourself or a search. The picture grows one step at a time.' })}
      </Text>
      <Flex gap="2" wrap="wrap">
        <TextField.Root
          value={query}
          placeholder={t('graph.knowledge.search', { defaultValue: 'Search records, people, topics' })}
          aria-label={t('graph.knowledge.search', { defaultValue: 'Search records, people, topics' })}
          onChange={(e) => setQuery(e.target.value)}
          onKeyDown={(e) => { if (e.key === 'Enter' && query.trim() && phase !== 'wait') void run(); }}
          style={{ minWidth: 240, flex: 1 }}
        />
        <Button highContrast disabled={!query.trim() || phase === 'wait'} onClick={() => void run()}>
          {phase === 'wait'
            ? t('graph.knowledge.finding', { defaultValue: 'Finding…' })
            : t('graph.knowledge.find', { defaultValue: 'Find' })}
        </Button>
        <Button variant="soft" onClick={() => props.onOpen('user:me')}>
          {t('graph.knowledge.me', { defaultValue: 'Me' })}
        </Button>
      </Flex>
      {phase === 'empty' ? <Text size="2" color="gray">{t('graph.knowledge.none', { defaultValue: 'Nothing you can read matches.' })}</Text> : null}
      {phase === 'error' ? <Text size="2" color="red">{t('graph.knowledge.searchFailed', { defaultValue: 'Search could not be completed.' })}</Text> : null}
      {hits.map((hit) => (
        <Button key={hit.id} variant="ghost" style={{ justifyContent: 'flex-start' }} onClick={() => props.onOpen(hit.id)}>
          {hit.label || hit.kind || hit.id}
        </Button>
      ))}
    </Flex>
  );
}
