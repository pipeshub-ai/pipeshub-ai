'use client';

import { useRef } from 'react';
import { Box, Flex, SegmentedControl } from '@radix-ui/themes';
import { ShimmerBar } from '@/app/components/data-display/page-skeletons';
import { FilterDropdown, DateRangePicker, type DateFilterType } from '@/app/components/ui';
import { useTranslation } from 'react-i18next';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { scrollEdgeFade, useScrollEdges } from '@/lib/hooks/use-scroll-edges';
import { ARTIFACTS_OWNERSHIP_TABS, GALLERY_ARTIFACT_TYPES, type ArtifactsOwnership } from '../types';
import { useArtifactsStore } from '../store';

const TYPE_ICONS: Record<string, string> = {
  IMAGE: 'image',
  CHART: 'bar_chart',
  DOCUMENT: 'description',
  SPREADSHEET: 'table_chart',
  PRESENTATION: 'slideshow',
  DATA_FILE: 'dataset',
  CODE: 'code',
  CODE_OUTPUT: 'terminal',
  OTHER: 'draft',
};

function epochToIso(epoch?: number): string | undefined {
  if (epoch == null) return undefined;
  const date = new Date(epoch);
  if (Number.isNaN(date.getTime())) return undefined;
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, '0');
  const day = String(date.getDate()).padStart(2, '0');
  return `${year}-${month}-${day}`;
}

function isoToEpochStart(iso: string): number {
  return new Date(`${iso}T00:00:00`).getTime();
}

function isoToEpochEnd(iso: string): number {
  return new Date(`${iso}T23:59:59.999`).getTime();
}

export function ArtifactsFilterBar() {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const rowRef = useRef<HTMLDivElement>(null);
  const edges = useScrollEdges(rowRef);
  const artifactTypes = useArtifactsStore((s) => s.artifactTypes);
  const dateFrom = useArtifactsStore((s) => s.dateFrom);
  const dateTo = useArtifactsStore((s) => s.dateTo);
  const ownership = useArtifactsStore((s) => s.ownership);
  const counts = useArtifactsStore((s) => s.counts);
  // The counts arrive with the first list response; until then (0) would claim an empty account.
  const countsPending = useArtifactsStore((s) => s.isLoading && s.items.length === 0 && s.counts.all === 0);
  const setArtifactTypes = useArtifactsStore((s) => s.setArtifactTypes);
  const setDateRange = useArtifactsStore((s) => s.setDateRange);
  const setOwnership = useArtifactsStore((s) => s.setOwnership);

  const typeOptions = GALLERY_ARTIFACT_TYPES.map((value) => ({
    value,
    label: t(`artifacts.types.${value}`, { defaultValue: value.replaceAll('_', ' ') }),
    icon: TYPE_ICONS[value] || 'description',
  }));

  const handleDateApply = (startDate: string, endDate: string | undefined, dateType: DateFilterType) => {
    if (dateType === 'on') {
      setDateRange(isoToEpochStart(startDate), isoToEpochEnd(startDate));
      return;
    }
    if (dateType === 'before') {
      setDateRange(undefined, isoToEpochEnd(startDate));
      return;
    }
    if (dateType === 'after') {
      setDateRange(isoToEpochStart(startDate), undefined);
      return;
    }
    setDateRange(
      isoToEpochStart(startDate),
      endDate ? isoToEpochEnd(endDate) : isoToEpochEnd(startDate),
    );
  };

  return (
    <Flex
      ref={rowRef}
      align="center"
      gap="2"
      wrap={isMobile ? 'nowrap' : 'wrap'}
      // Phones keep the one row and scroll it, as the Collections filters do.
      className={isMobile ? 'kb-filter-bar-mobile no-scrollbar' : undefined}
      style={{
        padding: isMobile ? 'var(--space-2)' : 'var(--space-2) var(--space-4)',
        borderBottom: '1px solid var(--border-subtle)',
        flexShrink: 0,
        ...(isMobile ? { overflowX: 'auto', ...scrollEdgeFade(edges) } : undefined),
      }}
    >
      {/* Radix gives every segment the widest label's width, so phones get short labels. */}
      <Box>
        <SegmentedControl.Root
          value={ownership}
          onValueChange={(value) => setOwnership(value as ArtifactsOwnership)}
          size="1"
          style={{ height: 'var(--control-sm)' }}
        >
          {ARTIFACTS_OWNERSHIP_TABS.map((tab) => (
            <SegmentedControl.Item key={tab} value={tab}>
              <Flex as="span" align="center" gap="1">
                {t(isMobile ? `artifacts.tabsShort.${tab}` : `artifacts.tabs.${tab}`)}
                {countsPending ? (
                  <ShimmerBar width={18} height={10} radius="999px" />
                ) : (
                  <span style={{ color: 'var(--text-secondary)' }}>({counts[tab]})</span>
                )}
              </Flex>
            </SegmentedControl.Item>
          ))}
        </SegmentedControl.Root>
      </Box>
      <FilterDropdown
        label={t('filter.type')}
        icon="category"
        options={typeOptions}
        selectedValues={artifactTypes}
        onSelectionChange={setArtifactTypes}
        pluralLabel={t('filter.type')}
      />
      <DateRangePicker
        label={t('filter.dateCreated')}
        icon="calendar_today"
        startDate={epochToIso(dateFrom)}
        endDate={epochToIso(dateTo)}
        dateType={dateFrom && dateTo && epochToIso(dateFrom) !== epochToIso(dateTo) ? 'between' : dateFrom && dateTo ? 'on' : dateFrom ? 'after' : dateTo ? 'before' : undefined}
        onApply={handleDateApply}
        onClear={() => setDateRange(undefined, undefined)}
      />
    </Flex>
  );
}
