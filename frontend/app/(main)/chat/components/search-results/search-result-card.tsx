'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Box, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { Badge } from '@/app/components/ui/badge';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { ConnectorIcon } from '@/app/components/ui/ConnectorIcon';
import { isLocalFsConnectorType } from '@/app/(main)/workspace/connectors/utils/local-fs-helpers';
import { openRecordSource } from '@/chat/utils/open-record-source';
import { safeRecordUrl } from '@/lib/utils/safe-record-url';
import { getConnectorConfig } from '../message-area/response-tabs/citations/utils';
import type { RecordPerson, SearchResultItem } from '@/chat/types';
import { DemoSourceBadge } from '@/app/(main)/workspace/connectors/demo-data/components';
import { RecordProvenance } from './record-provenance';

interface SearchResultCardProps {
  result: SearchResultItem;
  onOpenSource: (result: SearchResultItem) => void;
  onPreview: (result: SearchResultItem) => void;
  /** A name on the card was clicked: narrow the results to that person. */
  onPickAuthor?: (person: RecordPerson) => void;
  onPickModifier?: (person: RecordPerson) => void;
  /** Shown under the card's own badges. */
  extras?: React.ReactNode;
}

export function SearchResultCard({
  result,
  onOpenSource,
  onPreview,
  onPickAuthor,
  onPickModifier,
  extras,
}: SearchResultCardProps) {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const { metadata, content, score } = result;
  const config = getConnectorConfig(metadata.connector, metadata.connectorInstanceName);

  const isCollectionSource = metadata.origin === 'UPLOAD';
  const isLocalFsSource = isLocalFsConnectorType(metadata.connector ?? '');
  let openInLabel = t('chat.recordActions.open', { source: config.label });
  if (isLocalFsSource) openInLabel = t('chat.recordActions.openIn', { source: config.label });
  if (isCollectionSource) openInLabel = t('chat.recordActions.openInCollections');

  // 44px minimum touch target on mobile (frontend/CLAUDE.md). Both header
  // actions share the value so they stay the same height side by side.

  const pageNums = metadata.pageNum?.filter((p): p is number => p !== null) ?? [];
  const blockNums = metadata.blockNum?.filter((b): b is number => b !== null) ?? [];
  const hasLocationBadges = pageNums.length > 0 || blockNums.length > 0;
  const canOpenSource =
    isLocalFsSource ||
    (!metadata.hideWeburl && !!safeRecordUrl(metadata.webUrl));
  // Same gate as the Chat citation card (citation-card.tsx) — only files (not web
  // links) can be streamed into the preview panel.
  const showPreview =
    metadata.recordType?.toUpperCase() === 'FILE' &&
    metadata.connector?.toUpperCase() !== 'WEB';

  const handleOpenSource = async () => {
    await openRecordSource({
      recordId: metadata.recordId,
      connector: metadata.connector,
      origin: metadata.origin,
      webUrl: metadata.webUrl,
      hideWeburl: metadata.hideWeburl,
    });
    onOpenSource(result);
  };

  return (
    <Flex
      direction="column"
      style={{
        backgroundColor: 'var(--surface-subtle)',
        border: '1px solid var(--border-subtle)',
        borderRadius: 'var(--radius-1)',
        padding: 'var(--space-4)',
        gap: 'var(--space-4)',
      }}
    >
      {/* ── HEADER — record name + action buttons ──────────────────── */}
      <Flex direction="column" gap="1">
        {/* On a phone the two buttons leave the name no room beside them, so they go under it. */}
        <Flex
          direction={isMobile ? 'column' : 'row'}
          align={isMobile ? 'stretch' : 'center'}
          justify="between"
          gap="2"
          data-testid="search-result-header"
        >
          {/* Left: connector icon + record name */}
          <Flex align="center" gap="2" style={{ flex: isMobile ? undefined : 1, minWidth: 0 }}>
            <ConnectorIcon type={metadata.connector} size={16} />
            <Text
              size="2"
              weight="medium"
              title={metadata.recordName}
              style={{
                color: 'var(--text-primary)',
                lineHeight: 'var(--line-height-2)',
                overflow: 'hidden',
                textOverflow: 'ellipsis',
                whiteSpace: 'nowrap',
                flex: 1,
              }}
            >
              {metadata.recordName}
            </Text>
            <DemoSourceBadge connectorId={metadata.connectorId} />
          </Flex>

          {/* Right: action buttons */}
          <Flex align="center" gap="2" style={{ flexShrink: 0 }}>
            {/* "Open [Source]" outline button. Local FS uses a native desktop reveal when available. */}
            {canOpenSource && (
              <Button intent="secondary" size="sm" type="button" className="touch-size" onClick={handleOpenSource}>
                {openInLabel}
              </Button>
            )}

            {/* "Preview" button — only for previewable files, same as citation-card.tsx */}
            {showPreview && (
              <Button
                size="sm"
                onClick={() => onPreview(result)}
                className="touch-size"
              >
                {t('chat.recordActions.preview')}
              </Button>
            )}
          </Flex>
        </Flex>

        {/* Where it lives and who made it, as the source reports it; the sync time is in a tooltip */}
        <RecordProvenance
          metadata={metadata}
          sourceLabel={config.sourceLabel}
          onPickAuthor={onPickAuthor}
          onPickModifier={onPickModifier}
        />
      </Flex>

      {/* ── BODY — blockquote of content ───────────────────────────── */}
      {content && (
        <Box
          style={{
            borderLeft: '4px solid var(--accent-a6)',
            paddingLeft: 'var(--space-3)',
          }}
        >
          <Text
            size="2"
            style={{
              color: 'var(--text-primary)',
              lineHeight: 'var(--line-height-2)',
              display: '-webkit-box',
              WebkitLineClamp: 4,
              WebkitBoxOrient: 'vertical',
              overflow: 'hidden',
            }}
          >
            {content}
          </Text>
        </Box>
      )}

      {/* ── FOOTER — relevance score + location badges ─────────────── */}
      <Flex gap="2" wrap="wrap">
        {/* Relevance score badge */}
        <Badge
          tone="accent"
          style={{
            background: 'var(--accent-a3)',
            color: 'var(--accent-a11)',
          }}
        >
          {t('chat.recordActions.relevance', { percent: Math.round(score * 100) })}
        </Badge>

        {/* Page / paragraph location badges */}
        {hasLocationBadges && (
          <>
            {pageNums.map((p) => (
              <Badge
                key={`page-${p}`}
              >
                {t('filePreview.page', { number: p })}
              </Badge>
            ))}
            {blockNums.map((b) => (
              <Badge
                key={`block-${b}`}
              >
                {t('filePreview.paragraph', { number: b })}
              </Badge>
            ))}
          </>
        )}
      </Flex>
      {extras}
    </Flex>
  );
}
