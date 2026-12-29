'use client';

import { useEffect, useState } from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { IconTile } from '@/app/components/ui/icon-tile';
import { Notice } from '@/app/components/ui/notice';
import { SearchField } from '@/app/components/ui/search-field';

export interface KnowledgeHit {
  id: string;
  label?: string;
  kind?: string;
}

/** Shown only before a knowledge picture is open. */
export function KnowledgeStart(props: {
  onOpen: (id: string) => void;
  onSearch: (query: string) => Promise<KnowledgeHit[]>;
  /** The apps (connector instances) the caller can open, by instance name. */
  onApps: () => Promise<KnowledgeHit[]>;
}) {
  const { t } = useTranslation();
  const [query, setQuery] = useState('');
  const [hits, setHits] = useState<KnowledgeHit[]>([]);
  const [apps, setApps] = useState<KnowledgeHit[]>([]);
  useEffect(() => {
    let live = true;
    props.onApps().then((found) => { if (live) setApps(found); }).catch(() => { if (live) setApps([]); });
    return () => { live = false; };
    // Loaded once when the start page appears.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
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

  const wait = phase === 'wait';
  return (
    <Flex direction="column" gap="4" role="search" className="enter" style={{ maxWidth: 640, width: '100%', margin: 'clamp(0px, 16vh, 160px) auto 0' }}>
      <Flex direction="column" align="center" gap="3">
        <IconTile icon="hub" tone="accent" size="lg" />
        <Text size="4" weight="medium" align="center" style={{ color: 'var(--text-primary)', textWrap: 'balance' }}>
          {t('graph.knowledge.lead', { defaultValue: 'Start from yourself or a search. The picture grows one step at a time.' })}
        </Text>
      </Flex>
      <Flex gap="2" wrap="wrap">
        <SearchField
          value={query}
          placeholder={t('graph.knowledge.search', { defaultValue: 'Search records, people, topics' })}
          onChange={setQuery}
          onKeyDown={(e) => { if (e.key === 'Enter' && query.trim() && !wait) void run(); }}
          style={{ minWidth: 0, flex: '1 1 160px' }}
        />
        <Button disabled={!query.trim()} loading={wait} onClick={() => void run()}>
          {t('graph.knowledge.find', { defaultValue: 'Find' })}
        </Button>
        <Button intent="accent" icon="person" onClick={() => props.onOpen('user:me')}>
          {t('graph.knowledge.me', { defaultValue: 'Me' })}
        </Button>
      </Flex>
      {phase === 'empty' ? <Text size="2" color="gray">{t('graph.knowledge.none', { defaultValue: 'Nothing you can read matches.' })}</Text> : null}
      {phase === 'error' ? (
        <Notice tone="danger" role="alert" action={<Button intent="secondary" size="sm" onClick={() => void run()}>{t('graph.ui.action.retry')}</Button>}>
          {t('graph.knowledge.searchFailed', { defaultValue: 'Search could not be completed.' })}
        </Notice>
      ) : null}
      {wait ? <ListSkeleton variant="menu-row" count={3} statusLabel={t('graph.knowledge.finding', { defaultValue: 'Finding…' })} /> : null}
      {!wait && hits.length ? (
        <Flex direction="column" className="enter-fade">
          {hits.map((hit) => (
            <Button intent="quiet" key={hit.id} style={{ justifyContent: 'flex-start' }} onClick={() => props.onOpen(hit.id)}>
              <Text truncate>{hit.label || hit.kind || hit.id}</Text>
            </Button>
          ))}
        </Flex>
      ) : null}
      {apps.length ? (
        <Flex direction="column" gap="2" className="enter-fade">
          <Text size="2" weight="medium" color="gray">{t('graph.knowledge.apps', { defaultValue: 'Start from an app' })}</Text>
          <Flex gap="2" wrap="wrap">
            {apps.map((app) => (
              <Button intent="secondary" key={app.id} onClick={() => props.onOpen(app.id)}>
                {app.label || app.id}
              </Button>
            ))}
          </Flex>
        </Flex>
      ) : null}
    </Flex>
  );
}
