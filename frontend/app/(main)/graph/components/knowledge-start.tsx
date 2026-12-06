'use client';

import { useState } from 'react';
import { Button, Flex, Text, TextField } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';

export interface KnowledgeHit {
  id: string;
  label?: string;
}

/** The knowledge graph before anything is loaded: a search, and the caller's own starting points. */
export function KnowledgeStart(props: {
  userId?: string | null;
  onOpen: (id: string) => void;
  onSearch: (query: string) => Promise<KnowledgeHit[]>;
}) {
  const { t } = useTranslation();
  const [query, setQuery] = useState('');
  const [hits, setHits] = useState<KnowledgeHit[]>([]);
  const [empty, setEmpty] = useState(false);

  const run = async () => {
    const found = await props.onSearch(query.trim());
    setHits(found);
    setEmpty(found.length === 0);
  };

  return (
    <Flex direction="column" gap="3" role="search">
      <Text size="2" color="gray">
        {t('graph.knowledge.lead', { defaultValue: 'Start from something you can already open. The picture grows one step at a time.' })}
      </Text>
      <Flex gap="2" wrap="wrap">
        <TextField.Root
          value={query}
          placeholder={t('graph.knowledge.search', { defaultValue: 'Search records, people, topics' })}
          aria-label={t('graph.knowledge.search', { defaultValue: 'Search records, people, topics' })}
          onChange={(e) => setQuery(e.target.value)}
          onKeyDown={(e) => { if (e.key === 'Enter' && query.trim()) void run(); }}
          style={{ minWidth: 240, flex: 1 }}
        />
        <Button highContrast disabled={!query.trim()} onClick={() => void run()}>
          {t('graph.knowledge.find', { defaultValue: 'Find' })}
        </Button>
      </Flex>
      {props.userId ? (
        <Flex gap="2" wrap="wrap">
          <Button variant="soft" onClick={() => props.onOpen(`user:${props.userId}`)}>
            {t('graph.knowledge.me', { defaultValue: 'Me' })}
          </Button>
        </Flex>
      ) : null}
      {empty ? <Text size="2" color="gray">{t('graph.knowledge.none', { defaultValue: 'Nothing you can read matches.' })}</Text> : null}
      {hits.map((hit) => (
        <Button key={hit.id} variant="ghost" style={{ justifyContent: 'flex-start' }} onClick={() => props.onOpen(hit.id)}>
          {hit.label || hit.id}
        </Button>
      ))}
    </Flex>
  );
}
