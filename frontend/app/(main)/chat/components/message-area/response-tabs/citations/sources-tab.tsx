'use client';

import React, { useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Text, Box } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import type { RecordPerson, SearchResultItem } from '@/chat/types';
import { SearchFilterRow } from '../../../search-results/search-filter-row';
import { HiddenForNoPersonNote } from '../../../search-results/narrowing-notes';
import { EMPTY_NARROWING, narrowResults, narrowingCount, type ResultNarrowing } from '../../../search-results/narrowing';
import { PanelEmpty } from '../../../answer-panel/panel-empty';
import { ReferenceCard } from './citation-card';
import { getCitationCountBySource } from './utils';
import type { CitationMaps, CitationCallbacks, CitationData } from './types';

interface SourcesTabProps {
  citationMaps: CitationMaps;
  callbacks?: CitationCallbacks;
  /** No space above the first card: the column beside a chat pads its own body. */
  flush?: boolean;
}

/** The narrowing reads search-result metadata; a source's first citation carries the same fields. */
export function citationAsResult(c: CitationData): SearchResultItem {
  return {
    score: 0,
    citationType: c.citationType,
    content: c.content,
    metadata: {
      orgId: '',
      recordId: c.recordId,
      virtualRecordId: c.recordId,
      recordName: c.recordName,
      recordType: c.recordType,
      origin: c.origin ?? '',
      connector: c.connector,
      connectorId: c.connectorId,
      extension: c.extension,
      mimeType: c.mimeType,
      sourceCreatedAtTimestamp: c.sourceCreatedAtTimestamp,
      sourceLastModifiedTimestamp: c.sourceLastModifiedTimestamp,
      location: c.location,
      author: c.author,
      lastModifiedBy: c.lastModifiedBy,
    },
  };
}

/**
 * Content for the "Sources" tab: one card per record, in order of first appearance, with the count of citations to
 * it. Filters here narrow this list only; the answer above stays as it was written, and the note says so.
 */
export function SourcesTab({ citationMaps, callbacks, flush = false }: SourcesTabProps) {
  const { t } = useTranslation();
  const { sourcesOrder, sources, citations } = citationMaps;
  // A filter belongs to one set of sources: a regenerated or newly streamed answer starts unfiltered.
  const sourcesKey = sourcesOrder.join('\n');
  const [filterState, setFilterState] = useState<{ key: string; narrowing: ResultNarrowing }>({
    key: sourcesKey,
    narrowing: EMPTY_NARROWING,
  });
  const narrowing = filterState.key === sourcesKey ? filterState.narrowing : EMPTY_NARROWING;
  const setNarrowing = (next: ResultNarrowing) => setFilterState({ key: sourcesKey, narrowing: next });

  // A source the viewer cannot read now carries nothing to filter on, and is never listed here.
  const firstCitations = useMemo(
    () =>
      sourcesOrder
        .map((recordId) => {
          const id = sources[recordId];
          return id ? citations[id] : undefined;
        })
        .filter((c): c is CitationData => !!c && !c.unavailable),
    [sourcesOrder, sources, citations],
  );
  const asResults = useMemo(() => firstCitations.map(citationAsResult), [firstCitations]);
  const shownIds = useMemo(
    () => new Set(narrowResults(asResults, narrowing).map((r) => r.metadata.recordId)),
    [asResults, narrowing],
  );
  const active = narrowingCount(narrowing);

  // Sources the viewer cannot read are not listed, so "none" is about the list, not the answer's references.
  if (firstCitations.length === 0) {
    return (
      <PanelEmpty icon="description" title={t('chat.answerPanel.sourcesEmptyTitle')} body={t('chat.answerPanel.sourcesEmptyBody')} />
    );
  }

  const countsBySource = getCitationCountBySource(citationMaps);
  const pickCallbacks: CitationCallbacks = {
    ...callbacks,
    onPickAuthor: (p: RecordPerson) => setNarrowing({ ...narrowing, authorIds: [p.id] }),
    onPickModifier: (p: RecordPerson) => setNarrowing({ ...narrowing, modifierIds: [p.id] }),
  };
  const shown = firstCitations.filter((c) => shownIds.has(c.recordId));

  return (
    <Flex direction="column" gap="2" style={{ padding: flush ? '0 0 var(--space-4)' : 'var(--space-4) 0' }}>
      {/* Shown while a filter is on, too, so one left on can always be cleared. */}
      {(firstCitations.length > 1 || active > 0) && (
        <Box style={{ marginLeft: 'calc(-1 * var(--space-2))' }}>
          <SearchFilterRow results={asResults} value={narrowing} onChange={setNarrowing} />
        </Box>
      )}
      {active > 0 && (
        <Flex
          direction="column"
          gap="1"
          role="status"
          data-testid="sources-narrowing-note"
          style={{
            padding: 'var(--space-2) var(--space-3)',
            borderRadius: 'var(--radius-2)',
            backgroundColor: 'var(--olive-2)',
            border: '1px solid var(--olive-3)',
          }}
        >
          <Flex align="start" gap="2">
            <MaterialIcon name="info" size={16} color="var(--gray-11)" />
            <Text size="1" style={{ color: 'var(--gray-12)', lineHeight: 'var(--line-height-1)' }}>
              {t('search.sources.showing', { shown: shown.length, count: firstCitations.length })}{' '}
              {t('search.sources.answerUnchanged')}
            </Text>
          </Flex>
          <HiddenForNoPersonNote results={asResults} narrowing={narrowing} noun="sources" />
        </Flex>
      )}
      {active > 0 && shown.length === 0 && (
        <Flex direction="column" align="center" gap="1" style={{ padding: 'var(--space-5) var(--space-4)', textAlign: 'center' }}>
          <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>
            {t('search.sources.noneTitle')}
          </Text>
        </Flex>
      )}
      {shown.map((citation) => (
        <ReferenceCard
          key={citation.recordId}
          citation={citation}
          callbacks={pickCallbacks}
          currentTab="sources"
          citationCount={countsBySource[citation.recordId] ?? 0}
        />
      ))}
    </Flex>
  );
}
