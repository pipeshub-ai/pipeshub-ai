'use client';

import React from 'react';
import { Flex, Box, Text, Badge, Button } from '@radix-ui/themes';
import { ChatStarIcon } from '@/app/components/ui/chat-star-icon';
import { ConnectorIcon } from '@/app/components/ui/ConnectorIcon';
import { isLocalFsConnectorType } from '@/app/(main)/workspace/connectors/utils/local-fs-helpers';
import { openRecordSource } from '@/chat/utils/open-record-source';
import { getConnectorConfig, formatSyncLabel } from './utils';
import { DemoSourceBadge } from '@/app/(main)/workspace/connectors/demo-data/components';
import { FileIcon } from '@/app/components/ui/file-icon';
import { renderInlineMarkdown } from '@/app/components/ui/inline-markdown';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { useTranslation } from 'react-i18next';
import type { ResponseTab } from '@/chat/types';
import type { CitationData, CitationCallbacks } from './types';
import { ApprovedSourceBadge } from './approved-source-badge';

// ---------------------------------------------------------------------------
// ReferenceCard — single card used in both Sources and Citations tabs.
//
// Structure:
//   ┌─ HEADER ──────────────────────────────────────────────────────────────┐
//   │  [connector icon + label]          [sync badge?] [Open in…] [Preview]│
//   ├─ BODY ────────────────────────────────────────────────────────────────┤
//   │  [file icon + record name]                                           │
//   │  │ blockquote of cited text                                          │
//   │  [AI reason?]                                                        │
//   ├─ FOOTER ──────────────────────────────────────────────────────────────┤
//   │  [citation count badge?]  or  [page/paragraph badges?]               │
//   └──────────────────────────────────────────────────────────────────────-┘
//
// Elements marked with "?" are conditionally rendered based on `currentTab`.
// ---------------------------------------------------------------------------

interface ReferenceCardProps {
  citation: CitationData;
  callbacks?: CitationCallbacks;
  /** Which tab this card is being rendered in */
  currentTab: ResponseTab;
  /** Number of citations referencing this source (Sources tab footer) */
  citationCount?: number;
  /** AI-generated reason for this citation (Citations tab body) */
  reason?: string;
}

export function ReferenceCard({
  citation,
  callbacks,
  currentTab,
  citationCount,
  reason,
}: ReferenceCardProps) {
  const { t } = useTranslation();
  const isSourcesTab = currentTab === 'sources';
  const isCitationsTab = currentTab === 'citation';
  const isMobile = useIsMobile();

  const config = getConnectorConfig(citation.connector, citation.connectorInstanceName);

  // Determine if this is a collection (UPLOAD) or external connector source
  const isCollectionSource = citation.origin === 'UPLOAD';
  const isLocalFsSource = isLocalFsConnectorType(citation.connector ?? '');
  const openInLabel = isCollectionSource
    ? t('chat.recordActions.openInCollections')
    : t('chat.recordActions.openIn', { source: config.label });

  // Chat attachments are stored with connector === "ATTACHMENTS". They live in
  // the user's chat session only and have no Collections page to navigate to,
  // so the "Open in Collections" button should not be shown for them.
  const isAttachment = citation.connector?.toUpperCase() === 'ATTACHMENTS';
  const canOpenSource =
    !isAttachment &&
    (isCollectionSource ||
      isLocalFsSource ||
      (!citation.hideWeburl && !!citation.webUrl));

  // ── handlers ──────────────────────────────────────────────────────────
  const handleOpenInSource = async () => {
    if (isCollectionSource) {
      // Navigate to collections page
      callbacks?.onOpenInCollection?.(citation);
    } else {
      await openRecordSource(citation);
    }
  };

  const handlePreview = () => {
    if (callbacks?.onPreview) {
      callbacks.onPreview(citation);
    }
  };

  // ── derived values ────────────────────────────────────────────────────
  const showPreview =
    citation.recordType?.toUpperCase() === 'FILE' &&
    citation.connector?.toUpperCase() !== 'WEB';
  const syncLabel = isSourcesTab ? formatSyncLabel(citation.updatedAt) : undefined;
  const hasLocationBadges =
    isCitationsTab && (citation.pageNum?.length || citation.blockNum?.length);

  // ── render ────────────────────────────────────────────────────────────
  return (
    <Flex
      direction="column"
      style={{
        backgroundColor: 'var(--surface-subtle)',
        border: '1px solid var(--border-subtle)',
        borderRadius: 'var(--radius-1)',
        padding: 'var(--space-4)',
        gap: 'var(--space-6)',
        minWidth: 0,
      }}
    >
      {/* ── HEADER + BODY ───────────────────────────────────────────── */}
      <Flex direction="column" gap="4">
        {/* HEADER — connector label on the left, badge + buttons on the right.
            flexWrap:'wrap' means they share one row when the card is wide enough;
            the right group drops to the next line automatically when it isn't.
            No overflow:hidden on the card, so nothing is ever clipped. */}
        <Flex align="center" gap="2" style={{ flexWrap: 'wrap', rowGap: 'var(--space-2)' }}>
          {/* Left: connector icon + label — grows to fill available space, truncates long names */}
          <Flex align="center" gap="2" style={{ flex: 1, minWidth: 0 }}>
            <Box style={{ flexShrink: 0 }}>
              <ConnectorIcon type={citation.connector} size={18} />
            </Box>
            <Text
              size="2"
              style={{
                color: 'var(--text-secondary)',
                lineHeight: 'var(--line-height-2)',
                overflow: 'hidden',
                textOverflow: 'ellipsis',
                whiteSpace: 'nowrap',
              }}
            >
              {config.sourceLabel}
            </Text>
            <DemoSourceBadge connectorId={citation.connectorId} />
            <ApprovedSourceBadge approved={citation.approvedSource} />
          </Flex>

          {/* Right: sync badge + action buttons (desktop).
              flexWrap:'wrap' + minWidth:0 means the group wraps as a unit when
              the card is narrow, and individual buttons wrap within the group if
              even the group alone is too wide for the row. */}
          {!isMobile && (syncLabel || canOpenSource || showPreview) && (
            <Flex align="center" gap="2" style={{ flexWrap: 'wrap', minWidth: 0 }}>
              {syncLabel && (
                <Badge
                  size="2"
                  variant="soft"
                  style={{ fontWeight: 500, backgroundColor: 'var(--fill-ghost-hover)', color: 'var(--text-secondary)', flexShrink: 0 }}
                >
                  {syncLabel}
                </Badge>
              )}
              {canOpenSource && (
                <Button
                  size="1"
                  variant="outline"
                  color="gray"
                  onClick={handleOpenInSource}
                  style={{ cursor: 'pointer', border: '0px solid var(--gray-a7)', color: 'var(--text-secondary)', flexShrink: 0 }}
                >
                  {openInLabel}
                </Button>
              )}
              {showPreview && (
                <Button
                  size="1"
                  variant="solid"
                  onClick={handlePreview}
                  style={{ cursor: 'pointer', flexShrink: 0 }}
                >
                  {t('chat.recordActions.preview')}
                </Button>
              )}
            </Flex>
          )}
        </Flex>

        {/* BODY — file icon + record name, blockquote */}
        <Flex direction="column" gap={'2'}>
          {/* Record name with file icon */}
          <Flex align="center" gap="2" style={{ minWidth: 0 }}>
            <Box style={{ flexShrink: 0 }}>
              <FileIcon extension={citation.extension} size={16} />
            </Box>
            <Text
              size="3"
              weight="medium"
              style={{
                color: 'var(--text-primary)',
                lineHeight: 'var(--line-height-3)',
                overflow: 'hidden',
                textOverflow: 'ellipsis',
                whiteSpace: 'nowrap',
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
                {renderInlineMarkdown(citation.content)}
              </Text>
            </Box>
          )}
        </Flex>
      </Flex>

      {/* AI reason — citations tab only */}
      {isCitationsTab && reason && (
        <Flex align="center" gap="1" style={{ width: '100%' }}>
          <ChatStarIcon
            size={16}
            color="var(--accent-11)"
          />
          <Text
            size="2"
            style={{
              flex: 1,
              background:
                'linear-gradient(to right, var(--accent-12), var(--accent-7))',
              WebkitBackgroundClip: 'text',
              WebkitTextFillColor: 'transparent',
              backgroundClip: 'text',
              lineHeight: 'var(--line-height-2)',
            }}
          >
            &ldquo;{reason}&rdquo;
          </Text>
        </Flex>
      )}

      {/* ── FOOTER ──────────────────────────────────────────────────── */}

      {/* On mobile: single row with badges on left, action buttons on right.
          On desktop: badges in their own rows, action buttons stay in the header. */}
      {(isSourcesTab || hasLocationBadges || isMobile) && (
        <Flex align="center" justify="between" gap="2">
          {/* Left: citation count badge (sources) or location badges (citations) */}
          <Flex gap="2" wrap="wrap" align="center">
            {isSourcesTab && citationCount != null && citationCount > 0 && (
              <Badge
                size="1"
                variant="soft"
                style={{
                  background: 'var(--sky-a3)',
                  color: 'var(--sky-a11)',
                  fontWeight: 500,
                  borderRadius: 'var(--radius-2)',
                }}
              >
                {citationCount} {citationCount === 1 ? 'Citation' : 'Citations'}
              </Badge>
            )}
            {hasLocationBadges && (
              <>
                {citation.pageNum?.map((p) => (
                  <Badge
                    key={`page-${p}`}
                    size="2"
                    variant="soft"
                    color="gray"
                    style={{ fontWeight: 500, backgroundColor: 'var(--fill-ghost-hover)', color: 'var(--text-secondary)' }}
                  >
                    {t('filePreview.page', { number: p })}
                  </Badge>
                ))}
                {citation.blockNum?.map((b) => (
                  <Badge
                    key={`block-${b}`}
                    size="2"
                    variant="soft"
                    color="gray"
                    style={{ fontWeight: 500, backgroundColor: 'var(--fill-ghost-hover)', color: 'var(--text-secondary)' }}
                  >
                    {t('filePreview.paragraph', { number: b })}
                  </Badge>
                ))}
              </>
            )}
          </Flex>

          {/* Right: action buttons — mobile only (desktop has them in the header) */}
          {isMobile && (
            <Flex align="center" gap="1" style={{ flexShrink: 0 }}>
              {/* "Open in {Source}" outline button. Local FS uses a native desktop reveal when available. */}
              {canOpenSource && (<Button
                size="1"
                variant="outline"
                color="gray"
                onClick={handleOpenInSource}
                style={{ cursor: 'pointer', whiteSpace: 'nowrap', minHeight: '44px' }}
              >
                {openInLabel}
              </Button>)}

              {/* "Preview" button — only for previewable files */}
              {showPreview && (
                <Button
                  size="1"
                  variant="solid"
                  onClick={handlePreview}
                  style={{ cursor: 'pointer', minHeight: '44px' }}
                >
                  {t('chat.recordActions.preview')}
                </Button>
              )}
            </Flex>
          )}
        </Flex>
      )}
    </Flex>
  );
}
