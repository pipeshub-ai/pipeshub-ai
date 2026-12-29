'use client';

import { useState } from 'react';
import { Flex, Box, Text } from '@radix-ui/themes';
import { Card } from '@/app/components/ui/card';
import { Badge } from '@/app/components/ui/badge';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { formatSize, formatDate } from '@/lib/utils/formatters';
import { useTranslation } from 'react-i18next';
import type { ArtifactListItem } from '../types';
import { ArtifactActionMenu, type ArtifactActionHandlers } from './artifact-actions';
import { ArtifactThumbnail } from './artifact-thumbnail';
import { PaginationFooter, type PaginationState } from '@/app/components/data-display/pagination-footer';

interface ArtifactsGridViewProps extends ArtifactActionHandlers {
  items: ArtifactListItem[];
  pagination: PaginationState;
  onPageChange: (page: number) => void;
}

const ellipsis = { overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' } as const;

function GridCard({ item, handlers }: { item: ArtifactListItem; handlers: ArtifactActionHandlers }) {
  const { t } = useTranslation();
  const typeLabel = t(`artifacts.types.${item.artifactType}`, { defaultValue: item.artifactType });

  return (
    <Card
      padding="none"
      onPress={() => handlers.onPreview(item)}
      aria-label={item.name}
      style={{
        position: 'relative',
        overflow: 'hidden',
      }}
    >
      <Box style={{ height: 132, background: 'var(--surface-subtle)', borderBottom: '1px solid var(--border-subtle)' }}>
        <ArtifactThumbnail item={item} />
      </Box>
      <Box
        onClick={(e) => e.stopPropagation()}
        style={{
          position: 'absolute',
          top: 'var(--space-2)',
          right: 'var(--space-2)',
          background: 'var(--color-panel-solid)',
          borderRadius: 'var(--radius-2)',
          boxShadow: 'var(--shadow-1)',
          display: 'flex',
        }}
      >
        <ArtifactActionMenu item={item} handlers={handlers} t={t} />
      </Box>
      <Flex direction="column" gap="1" style={{ padding: 'var(--space-3)', minWidth: 0 }}>
        <Flex align="center" gap="2" style={{ minWidth: 0 }}>
          <Text size="2" weight="medium" style={{ ...ellipsis, color: 'var(--text-primary)' }} title={item.name}>
            {item.name}
          </Text>
          {item.version > 1 && (
            <Badge style={{ flexShrink: 0 }}>
              v{item.version}
            </Badge>
          )}
          {item.sourceRemoved && (
            <Badge style={{ flexShrink: 0 }} title={t('artifacts.sourceRemoved.hint')}>
              {t('artifacts.sourceRemoved.label')}
            </Badge>
          )}
        </Flex>
        <Text size="1" style={{ ...ellipsis, color: 'var(--text-secondary)' }}>
          {[typeLabel, formatSize(item.sizeInBytes ?? undefined), item.createdAt ? formatDate(item.createdAt) : null]
            .filter(Boolean)
            .join(' · ')}
        </Text>
        {item.conversationTitle && (
          <Flex align="center" gap="1" style={{ minWidth: 0, color: 'var(--text-secondary)' }}>
            <MaterialIcon name="chat_bubble_outline" size={12} />
            <Text size="1" style={ellipsis} title={item.conversationTitle}>
              {item.conversationTitle}
            </Text>
          </Flex>
        )}
      </Flex>
    </Card>
  );
}

export function ArtifactsGridView({ items, pagination, onPageChange, ...handlers }: ArtifactsGridViewProps) {
  // The cards follow one another in once; the next page, a sort or a refresh changes them in place.
  const [firstItems] = useState(items);
  return (
    <Flex direction="column" style={{ flex: 1, minHeight: 0 }}>
      <Box
        className={items === firstItems ? 'stagger' : undefined}
        style={{
          flex: 1,
          overflow: 'auto',
          padding: 'var(--space-4)',
          display: 'grid',
          gridTemplateColumns: 'repeat(auto-fill, minmax(200px, 1fr))',
          // Cards clip their overflow, so auto rows would squeeze them to fit a short viewport.
          gridAutoRows: 'max-content',
          gap: 'var(--space-4)',
          alignContent: 'start',
        }}
      >
        {items.map((item) => (
          <GridCard key={item.artifactId} item={item} handlers={handlers} />
        ))}
      </Box>
      <PaginationFooter pagination={pagination} onPageChange={onPageChange} />
    </Flex>
  );
}
