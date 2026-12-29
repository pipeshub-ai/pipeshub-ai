'use client';

import { ListRowsSkeleton } from '@/app/components/data-display/page-skeletons';
import React, { useState, useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Text, Box, Checkbox } from '@radix-ui/themes';
import { EmptyState } from '@/app/components/ui/empty-state';
import { SearchField } from '@/app/components/ui/search-field';
import { IconButton } from '@/app/components/ui/icon-button';
import { Button } from '@/app/components/ui/button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useConnectorsStore } from '../store';

// ========================================
// Component
// ========================================

export function SelectRecordsPage() {
  const {
    panelConnector,
    availableRecords,
    selectedRecords,
    isLoadingRecords,
    setSelectedRecords,
    setPanelView,
  } = useConnectorsStore();

  const { t } = useTranslation();
  const [searchQuery, setSearchQuery] = useState('');

  const connectorName = panelConnector?.name ?? 'Connector';

  // Filter records by search
  const filteredRecords = useMemo(() => {
    if (!searchQuery.trim()) return availableRecords;
    const q = searchQuery.toLowerCase();
    return availableRecords.filter((r) =>
      r.name.toLowerCase().includes(q)
    );
  }, [availableRecords, searchQuery]);

  // Selection helpers
  const selectedSet = useMemo(() => new Set(selectedRecords), [selectedRecords]);
  const allFilteredSelected =
    filteredRecords.length > 0 &&
    filteredRecords.every((r) => selectedSet.has(r.id));

  const toggleRecord = (id: string) => {
    if (selectedSet.has(id)) {
      setSelectedRecords(selectedRecords.filter((r) => r !== id));
    } else {
      setSelectedRecords([...selectedRecords, id]);
    }
  };

  const toggleSelectAll = () => {
    if (allFilteredSelected) {
      // Deselect all filtered records
      const filteredIds = new Set(filteredRecords.map((r) => r.id));
      setSelectedRecords(selectedRecords.filter((r) => !filteredIds.has(r)));
    } else {
      // Select all filtered records (add to existing)
      const existingSet = new Set(selectedRecords);
      const newIds = filteredRecords
        .map((r) => r.id)
        .filter((id) => !existingSet.has(id));
      setSelectedRecords([...selectedRecords, ...newIds]);
    }
  };

  const handleBack = () => {
    setPanelView('tabs');
  };

  const handleAdd = () => {
    setPanelView('tabs');
  };

  return (
    <Flex
      direction="column"
      style={{
        height: '100%',
        overflow: 'hidden',
      }}
    >
      {/* ── Header ── */}
      <Flex
        align="center"
        gap="2"
        style={{
          padding: '0 0 12px 0',
          flexShrink: 0,
        }}
      >
        <IconButton size="md" icon="arrow_back" aria-label={t('common.back')} onClick={handleBack} />
        <Flex align="center" gap="1">
          <Text size="2" style={{ color: 'var(--text-secondary)' }}>
            {connectorName}
          </Text>
          <MaterialIcon name="chevron_right" size={16} color="var(--text-secondary)" />
          <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
            {t('workspace.connectors.selectRecords.title')}
          </Text>
        </Flex>
      </Flex>

      {/* ── Search ── */}
      <Box style={{ flexShrink: 0, paddingBottom: 12 }}>
        <SearchField placeholder={t('form.search')} value={searchQuery} onChange={setSearchQuery} />
      </Box>

      {/* ── Records list ── */}
      <Box
        style={{
          flex: 1,
          overflow: 'auto',
          minHeight: 0,
        }}
      >
        {isLoadingRecords ? (
          <ListRowsSkeleton label={t('workspace.connectors.selectRecords.loading')} />
        ) : filteredRecords.length === 0 ? (
          <EmptyState
            title={searchQuery ? t('message.noResults') : t('workspace.connectors.selectRecords.emptyState')}
          />
        ) : (
          <Flex direction="column" className="enter-fade">
            {filteredRecords.map((record) => (
              <RecordRow
                key={record.id}
                name={record.name}
                checked={selectedSet.has(record.id)}
                onToggle={() => toggleRecord(record.id)}
              />
            ))}
          </Flex>
        )}
      </Box>

      {/* ── Footer ── */}
      <Flex
        align="center"
        justify="between"
        style={{
          flexShrink: 0,
          borderTop: '1px solid var(--border-subtle)',
          padding: '12px 0',
          marginTop: 'auto',
        }}
      >
        <Flex align="center" gap="2">
          <Checkbox
            checked={allFilteredSelected && filteredRecords.length > 0}
            onCheckedChange={toggleSelectAll}
          />
          <Text size="2" style={{ color: 'var(--text-secondary)' }}>
            {t('table.selected', { count: selectedRecords.length })}
          </Text>
        </Flex>

        <Flex align="center" gap="2">
          <Button intent="secondary" onClick={handleBack}>
            {t('common.back')}
          </Button>
          <Button
            disabled={selectedRecords.length === 0}
            onClick={handleAdd}
          >
            {t('workspace.connectors.selectRecords.addRecords')}
          </Button>
        </Flex>
      </Flex>
    </Flex>
  );
}

// ========================================
// Sub-components
// ========================================

function RecordRow({
  name,
  checked,
  onToggle,
}: {
  name: string;
  checked: boolean;
  onToggle: () => void;
}) {
  return (
    <Flex
      align="center"
      gap="2"
      onClick={onToggle}
      className="hover-row"
      style={{ minHeight: 36, padding: '0 12px', borderRadius: 'var(--radius-2)' }}
    >
      <Checkbox
        checked={checked}
        onCheckedChange={onToggle}
        onClick={(e: React.MouseEvent) => e.stopPropagation()}
      />
      <Text size="2" style={{ color: 'var(--text-primary)' }}>
        {name}
      </Text>
    </Flex>
  );
}
