'use client';

import React, { useState, useEffect, useLayoutEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { Blockquote, Flex, Text } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { Card } from '@/app/components/ui/card';
import { pressable } from '@/app/components/ui/pressable';
import { renderInlineMarkdown } from '@/app/components/ui/inline-markdown';
import type { PreviewCitation } from './types';

interface CitationsPanelProps {
  citations: PreviewCitation[];
  /** Currently active / synced citation ID */
  activeCitationId?: string | null;
  /** Called when a citation card is clicked */
  onCitationClick?: (citation: PreviewCitation) => void;
}

/**
 * Right-side citations panel shown alongside the document preview.
 *
 * Each citation card displays:
 *   – Label ("Citation 1", "Citation 2", …)
 *   – Blockquote of the cited text
 *   – Page / Paragraph location badges
 *
 * Syncs with the PDF viewer:
 *   – Active citation auto-scrolls into view (delayed 350ms for smooth UX)
 *   – Clicking a card triggers `onCitationClick` (parent navigates PDF)
 *
 * Visible only when `citations` is non-empty; the parent layout
 * (fixed-width column) sizes this panel — it fills the column width.
 */
export function CitationsPanel({
  citations,
  activeCitationId,
  onCitationClick,
}: CitationsPanelProps) {
  const { t } = useTranslation();
  const cardRefs = useRef<Map<string, HTMLDivElement>>(new Map());

  // Auto-scroll active citation into view (delayed for smoother UX)
  useEffect(() => {
    if (!activeCitationId) return;

    const timer = setTimeout(() => {
      const el = cardRefs.current.get(activeCitationId);
      if (el) {
        el.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      }
    }, 350);

    return () => clearTimeout(timer);
  }, [activeCitationId]);

  if (citations.length === 0) return null;

  return (
    <Flex
      direction="column"
      style={{
        width: '100%',
        minWidth: 0,
        alignSelf: 'stretch',
        flexShrink: 0,
        height: '100%',
        overflow: 'hidden',
        background:
          'linear-gradient(180deg, var(--surface-subtle) 0%, var(--surface-raised) 100%)',
      }}
    >
      {/* Header */}
      <Flex
        align="center"
        style={{
          minHeight: 40,
          padding: '0 var(--space-3)',
          backdropFilter: 'var(--frost-filter-subtle)',
          backgroundColor: 'var(--color-panel-translucent)',
          borderBottom: '1px solid var(--border-subtle)',
          flexShrink: 0,
        }}
      >
        <Text size="2" weight="medium">
          {t('chat.citations')}
        </Text>
      </Flex>

      {/* Citation cards */}
      <Flex
        direction="column"
        gap="2"
        className="file-preview-scroll-area keep-scrollbar"
        style={{
          flex: 1,
          overflow: 'auto',
          padding: 'var(--space-2)',
        }}
      >
        {citations.map((citation, index) => (
          <CitationCard
            key={citation.id}
            ref={(el: HTMLDivElement | null) => {
              if (el) cardRefs.current.set(citation.id, el);
              else cardRefs.current.delete(citation.id);
            }}
            citation={citation}
            index={index + 1}
            isActive={activeCitationId === citation.id}
            onClick={
              onCitationClick ? () => onCitationClick(citation) : undefined
            }
          />
        ))}
      </Flex>
    </Flex>
  );
}

// ── Individual citation card ────────────────────────────────────────────

/** Lines of citation text shown before "Show more" appears. */
const CITATION_CLAMP_LINES = 4;

export interface CitationCardProps {
  citation: PreviewCitation;
  /** 1-based display index */
  index: number;
  /** Whether this card is the active / synced citation */
  isActive?: boolean;
  /** Click handler */
  onClick?: () => void;
}

export const CitationCard = React.forwardRef<HTMLDivElement, CitationCardProps>(
  function CitationCard({ citation, index, isActive, onClick }, ref) {
    const { t } = useTranslation();
    const [expanded, setExpanded] = useState(false);
    const [isTruncated, setIsTruncated] = useState(false);
    const blockquoteRef = useRef<HTMLQuoteElement>(null);

    const hasLocationBadges =
      (citation.pageNumbers && citation.pageNumbers.length > 0) ||
      (citation.paragraphNumbers && citation.paragraphNumbers.length > 0);

    // Measure overflow and watch for container resizes so isTruncated stays
    // correct even when the sidebar is narrowed or the window is resized.
    // useLayoutEffect ensures the initial check runs before the first paint,
    // preventing a one-frame flash of the "Show more" button appearing late.
    useLayoutEffect(() => {
      if (expanded) return;
      const el = blockquoteRef.current;
      if (!el) return;

      const check = () => setIsTruncated(el.scrollHeight > el.clientHeight);
      check();

      const ro = new ResizeObserver(check);
      ro.observe(el);
      return () => ro.disconnect();
    }, [citation.content, expanded]);

    return (
      <Card ref={ref} padding="none" interactive={!!onClick} selected={isActive}>
        <Flex direction="column" gap="3" p="4" onClick={onClick}>
          {/* Label */}
          <Text size="1" weight="medium" style={{ color: 'var(--text-secondary)' }}>
            {/* The whole card takes the click; the keyboard gets there through its label. */}
            {onClick ? (
              <button type="button" className="title-link">
                {t('filePreview.citationLabel', { index })}
              </button>
            ) : (
              t('filePreview.citationLabel', { index })
            )}
          </Text>

          {/* Blockquote — clamped to CITATION_CLAMP_LINES when not expanded */}
          {citation.content && (
            <Flex direction="column" gap="1">
              <Blockquote
                ref={blockquoteRef as React.Ref<HTMLQuoteElement>}
                size="1"
                style={{
                  borderLeftColor: isActive ? 'var(--accent-9)' : 'var(--accent-a6)',
                  borderLeftWidth: '4px',
                  color: 'var(--text-primary)',
                  lineHeight: 'var(--line-height-1)',
                  paddingLeft: 'var(--space-3)',
                  margin: 0,
                  ...(!expanded && {
                    overflow: 'hidden',
                    display: '-webkit-box',
                    WebkitBoxOrient: 'vertical',
                    WebkitLineClamp: CITATION_CLAMP_LINES,
                  }),
                }}
              >
                {renderInlineMarkdown(citation.content)}
              </Blockquote>

              {(isTruncated || expanded) && (
                <Text
                  as="span"
                  size="1"
                  {...pressable((e) => {
                    e.stopPropagation();
                    setExpanded((prev) => !prev);
                  })}
                  aria-expanded={expanded}
                  style={{
                    color: 'var(--accent-11)',
                    cursor: 'pointer',
                    userSelect: 'none',
                    alignSelf: 'flex-start',
                    paddingLeft: 'var(--space-3)',
                    marginTop: 'var(--space-1)',
                  }}
                >
                  {expanded ? t('filePreview.showLess') : t('filePreview.showMore')}
                </Text>
              )}
            </Flex>
          )}

          {/* Location badges */}
          {hasLocationBadges && (
            <Flex gap="2" wrap="wrap">
              {citation.pageNumbers?.map((p) => (
                <Badge
                  key={`page-${p}`}
                >
                  {t(citation.slideNumber ? 'filePreview.slide' : 'filePreview.page', { number: p })}
                </Badge>
              ))}
              {citation.paragraphNumbers?.map((b) => (
                <Badge
                  key={`para-${b}`}
                >
                  {t('filePreview.paragraph', { number: b })}
                </Badge>
              ))}
            </Flex>
          )}
        </Flex>
      </Card>
    );
  },
);
