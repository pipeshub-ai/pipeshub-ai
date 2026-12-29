'use client';

import { useMemo, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Heading, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { SearchField } from '@/app/components/ui/search-field';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { CatalogGrid } from '@/app/(main)/workspace/components/catalog-card';
import { MCP_CATEGORIES } from '../categories';
import { useCatalogSearch } from '../hooks/use-catalog-search';
import { McpServerCard } from '../team/components/mcp-server-card';
import type { McpCategory, McpMyServerEntry, McpServerTemplate } from '../types';

interface McpDiscoverProps {
  /** The catalog entries this person may add. */
  catalog: McpServerTemplate[];
  instances: McpMyServerEntry[];
  /** Shown under the section's heading; without it the heading is left out (the host names it). */
  description?: string;
  /** Shown above the grid when nothing is searched or picked, such as servers popular here. */
  highlights?: ReactNode;
  onOpen: (template: McpServerTemplate) => void;
  onAdd: (template: McpServerTemplate) => void;
}

/** The catalog to browse: search by name or by what a server does, or pick a category. */
export function McpDiscover({ catalog, instances, description, highlights, onOpen, onAdd }: McpDiscoverProps) {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const [query, setQuery] = useState('');
  const [category, setCategory] = useState<McpCategory | null>(null);
  const q = query.trim();
  const { results, searching } = useCatalogSearch(query, catalog);

  const addedCount = useMemo(() => {
    const counts = new Map<string, number>();
    instances.forEach((i) => i.typeId && counts.set(i.typeId, (counts.get(i.typeId) ?? 0) + 1));
    return counts;
  }, [instances]);

  const counts = useMemo(() => {
    const byCategory = new Map<McpCategory, number>();
    catalog.forEach((tpl) => tpl.category && byCategory.set(tpl.category, (byCategory.get(tpl.category) ?? 0) + 1));
    return byCategory;
  }, [catalog]);

  const shown = useMemo(() => {
    const inCategory = (tpl: McpServerTemplate) => !category || tpl.category === category;
    if (results) return results.filter(inCategory);
    return catalog.filter(inCategory).sort(
      (a, b) =>
        Number((addedCount.get(a.typeId) ?? 0) > 0) - Number((addedCount.get(b.typeId) ?? 0) > 0) ||
        a.displayName.localeCompare(b.displayName, undefined, {
          sensitivity: 'base',
        }),
    );
  }, [catalog, category, results, addedCount]);

  const label = (id: McpCategory) => t(`workspace.mcpServers.categories.${id}`);
  const chip = (id: McpCategory | null, text: string, count: number, icon?: string) => {
    const on = category === id;
    return (
      <Button
        key={id ?? 'all'}
        intent="secondary"
        size="sm"
        icon={icon}
        active={on}
        onClick={() => setCategory(id)}
        style={{ flexShrink: 0 }}
      >
        {text}
        <Text size="1" style={{ opacity: 0.75, fontVariantNumeric: 'tabular-nums' }}>
          {count}
        </Text>
      </Button>
    );
  };

  const heading = q
    ? t('workspace.mcpServers.discover.resultsFor', {
        count: shown.length,
        query: q,
      })
    : category
      ? label(category)
      : t('workspace.mcpServers.discover.allServers');

  return (
    <Flex direction="column" gap="4" style={{ width: '100%' }} data-testid="mcp-discover">
      {description !== undefined && (
        <Flex direction="column" gap="1">
          <Heading as="h2" size="4" weight="medium" style={{ color: 'var(--text-primary)' }}>
            {t('workspace.mcpServers.discover.title')}
          </Heading>
          <Text size="2" style={{ color: 'var(--text-secondary)' }}>
            {description}
          </Text>
        </Flex>
      )}

      <SearchField
        value={query}
        onChange={setQuery}
        loading={searching}
        placeholder={t('workspace.mcpServers.discover.searchPlaceholder')}
        aria-label={t('workspace.mcpServers.discover.searchLabel')}
      />

      <Flex
        role="group"
        aria-label={t('workspace.mcpServers.discover.categoriesLabel')}
        gap="2"
        wrap={isMobile ? 'nowrap' : 'wrap'}
        className={isMobile ? 'no-scrollbar' : undefined}
        style={isMobile ? { overflowX: 'auto', paddingBottom: 'var(--space-1)' } : undefined}
      >
        {chip(null, t('workspace.mcpServers.discover.all'), catalog.length)}
        {MCP_CATEGORIES.filter((c) => counts.get(c.id)).map((c) =>
          chip(c.id, label(c.id), counts.get(c.id) ?? 0, c.icon),
        )}
      </Flex>

      {!q && !category && highlights}

      <Flex direction="column" gap="3">
        {(searching || shown.length > 0) && (
          <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }} aria-live="polite">
            {searching ? t('workspace.mcpServers.discover.searching') : heading}
          </Text>
        )}
        <CatalogGrid
          empty={
            searching ? null : (
              <Text size="2" style={{ color: 'var(--text-secondary)' }} aria-live="polite">
                {t('workspace.mcpServers.discover.noMatch', { query: q })}
              </Text>
            )
          }
        >
          {shown.map((tpl) => (
            <McpServerCard
              key={tpl.typeId}
              title={tpl.displayName}
              description={tpl.description}
              iconUrl={tpl.icon}
              typeId={tpl.typeId}
              categoryLabel={tpl.category ? label(tpl.category) : undefined}
              matchedCapability={tpl.matchedCapability}
              addedCount={addedCount.get(tpl.typeId) ?? 0}
              onOpen={() => onOpen(tpl)}
              onSetup={() => onAdd(tpl)}
            />
          ))}
        </CatalogGrid>
      </Flex>
    </Flex>
  );
}
