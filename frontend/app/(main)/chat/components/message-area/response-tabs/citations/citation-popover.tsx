'use client';

import React, { memo } from 'react';
import { useTranslation } from 'react-i18next';
import { Link } from '@/lib/navigation';
import { Flex, Box, Text, Badge, Button } from '@radix-ui/themes';
import { ConnectorIcon } from '@/app/components/ui/ConnectorIcon';
import { isLocalFsConnectorType } from '@/app/(main)/workspace/connectors/utils/local-fs-helpers';
import { openRecordSource } from '@/chat/utils/open-record-source';
import { getConnectorConfig } from './utils';
import { FileIcon } from '@/app/components/ui/file-icon';
import { renderInlineMarkdown } from '@/app/components/ui/inline-markdown';
import type { CitationData } from './types';
import { ApprovedSourceBadge } from './approved-source-badge';

interface CitationPopoverContentProps {
  citation: CitationData;
  onPreview?: (citation: CitationData) => void;
  onOpenInCollection?: (citation: CitationData) => void;
}

/**
 * Expanded citation preview shown in the citation popover.
 */
function CitationPopoverContentInner({
  citation,
  onPreview,
  onOpenInCollection,
}: CitationPopoverContentProps) {
  const { t } = useTranslation();
  const config = getConnectorConfig(citation.connector, citation.connectorInstanceName);

  // Determine if this is a collection (UPLOAD) or external connector source
  const isCollectionSource = citation.origin === 'UPLOAD';
  const isLocalFsSource = isLocalFsConnectorType(citation.connector ?? '');
  const openInLabel = isCollectionSource
    ? t('chat.recordActions.openInCollections')
    : t('chat.recordActions.openIn', { source: config.label });
  const isAttachment = citation.connector?.toUpperCase() === 'ATTACHMENTS';
  const canOpenSource =
    !isAttachment &&
    (isCollectionSource ||
      isLocalFsSource ||
      (!citation.hideWeburl && !!citation.webUrl));

  const handleOpenInSource = async () => {
    if (isCollectionSource) {
      // Navigate to collections page
      onOpenInCollection?.(citation);
    } else {
      await openRecordSource(citation);
    }
  };

  const handlePreview = () => {
    if (onPreview) {
      onPreview(citation);
    }
  };

  return (
    <Flex direction="column" gap="4">
      {/* ── Header: source + action buttons ── */}
      <Flex align="center" justify="between" width="100%" gap="2">
        <Flex align="center" gap="2" style={{ minWidth: 0 }}>
          <ConnectorIcon type={citation.connector} size={16} />
          <Text
            size="1"
            title={config.sourceLabel}
            style={{
              color: 'var(--text-secondary)',
              lineHeight: 'var(--line-height-1)',
              whiteSpace: 'nowrap',
              overflow: 'hidden',
              textOverflow: 'ellipsis',
            }}
          >
            {config.sourceLabel}
          </Text>
          <ApprovedSourceBadge approved={citation.approvedSource} />
        </Flex>

        <Flex align="center" gap="2" style={{ flexShrink: 0 }}>
          {canOpenSource && !isLocalFsSource && !isCollectionSource && citation.webUrl && !citation.hideWeburl && (
            <Button asChild size="1" variant="surface" color="gray" radius="small">
              <Link
                href={citation.webUrl}
                target="_blank"
                rel="noopener noreferrer"
                style={{ whiteSpace: 'nowrap' }}
              >
                {openInLabel}
              </Link>
            </Button>
          )}

          {canOpenSource && (isLocalFsSource || isCollectionSource) && (
            <Button
              size="1"
              variant="surface"
              color="gray"
              radius="small"
              onClick={handleOpenInSource}
              style={{ cursor: 'pointer', whiteSpace: 'nowrap' }}
            >
              {openInLabel}
            </Button>
          )}

          
          {citation.recordType?.toUpperCase() === 'FILE' &&
            citation.connector?.toUpperCase() !== 'WEB' && (
              <Button
              size="1"
              variant="solid"
              onClick={handlePreview}
              style={{ cursor: 'pointer' }}
            >
              {t('chat.recordActions.preview')}
            </Button>
          )}
        </Flex>
      </Flex>

      {/* ── Record info + cited content ── */}
      <Flex direction="column" gap="1">
        {/* Record name with file icon */}
        <Flex align="start" gap="2">
          <FileIcon extension={citation.extension} size={16} />
          <Text
            size="2"
            weight="medium"
            style={{
              color: 'var(--text-primary)',
              lineHeight: 'var(--line-height-2)',
              wordBreak: 'break-word',
            }}
          >
            {citation.recordName}
          </Text>
        </Flex>

        {/* Cited text as blockquote */}
        {citation.content && (
          <Box
            style={{
              borderLeft: '4px solid var(--accent-a6)',
              paddingLeft: 'var(--space-3)',
              marginTop: 'var(--space-1)',
            }}
          >
            <Text
              size="1"
              style={{
                color: 'var(--text-primary)',
                lineHeight: 'var(--line-height-1)',
                display: '-webkit-box',
                WebkitLineClamp: 4,
                WebkitBoxOrient: 'vertical',
                overflow: 'hidden',
              }}
            >
              {renderInlineMarkdown(citation.content)}
            </Text>
          </Box>
        )}
      </Flex>

      {/* ── Location badges (page / paragraph) ── */}
      {(citation.pageNum?.length || citation.blockNum?.length) ? (
        <Flex gap="2" wrap="wrap">
          {citation.pageNum?.map((p) => (
            <Badge
              key={`page-${p}`}
              size="1"
              variant="soft"
              color="gray"
              style={{ fontWeight: 400 }}
            >
              {t('chat.citationPopover.page', { page: p })}
            </Badge>
          ))}
          {citation.blockNum?.map((b) => (
            <Badge
              key={`block-${b}`}
              size="1"
              variant="soft"
              color="gray"
              style={{ fontWeight: 400 }}
            >
              {t('chat.citationPopover.paragraph', { paragraph: b })}
            </Badge>
          ))}
        </Flex>
      ) : null}
    </Flex>
  );
}

export const CitationPopoverContent = memo(CitationPopoverContentInner);
