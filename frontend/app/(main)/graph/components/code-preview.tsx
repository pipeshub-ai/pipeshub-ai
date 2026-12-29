'use client';

import { useEffect, useState } from 'react';
import { Box, Flex, Link, Text } from '@radix-ui/themes';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { useTranslation } from 'react-i18next';
import type { CodeLines } from '../types';

export type ReadLines = (recordId: string, from: number, to: number, signal: AbortSignal) => Promise<CodeLines | null>;

export interface CodePreviewProps {
  recordId: string;
  from: number;
  to: number;
  /** The line to mark: where a link was found. */
  highlight?: number;
  read: ReadLines;
}

/**
 * The lines a symbol or a link is about, read through the same access check as every code read, with a link to
 * them in the repository. A read that fails says so in one line; nothing else on the panel waits for it.
 */
export function CodePreview({ recordId, from, to, highlight, read }: CodePreviewProps) {
  const { t } = useTranslation();
  const [state, setState] = useState<{ key: string; lines?: CodeLines | null; failed?: boolean } | null>(null);
  const key = `${recordId}:${from}-${to}`;

  useEffect(() => {
    const abort = new AbortController();
    setState({ key });
    read(recordId, from, to, abort.signal)
      .then((lines) => setState({ key, lines }))
      .catch(() => {
        if (!abort.signal.aborted) setState({ key, failed: true });
      });
    return () => abort.abort();
  }, [key]);

  if (!state || state.key !== key || (state.lines === undefined && !state.failed)) {
    return (
      <ListSkeleton variant="text" count={5} statusLabel={t('graph.code.loading')} />
    );
  }
  if (state.failed || !state.lines) return <Text size="1" color="gray">{t('graph.code.failed')}</Text>;
  const { startLine, code, webUrl } = state.lines;
  return (
    <Flex direction="column" gap="2">
      <Box
        asChild
        style={{
          margin: 0,
          maxHeight: 320,
          overflow: 'auto',
          background: 'var(--surface-subtle)',
          border: '1px solid var(--border-strong)',
          borderRadius: 'var(--radius-2)',
          padding: '6px 0',
          fontFamily: 'var(--code-font-family)',
          fontSize: 'var(--font-size-1)',
          lineHeight: 1.55,
          tabSize: 2,
        }}
      >
        <pre aria-label={t('graph.code.title')}>
          {code.split('\n').map((text, i) => {
            const line = startLine + i;
            return (
              <div key={line} style={{ display: 'flex', whiteSpace: 'pre', paddingRight: 10, background: line === highlight ? 'var(--accent-a4)' : undefined }}>
                <span aria-hidden="true" style={{ flex: 'none', width: '4em', paddingRight: 10, textAlign: 'right', color: 'var(--text-secondary)', userSelect: 'none' }}>
                  {line}
                </span>
                {text}
              </div>
            );
          })}
        </pre>
      </Box>
      {/* The link is a stored record field: only a web address becomes a link. */}
      {webUrl && /^https?:\/\//i.test(webUrl) ? (
        <Link href={webUrl} target="_blank" rel="noopener noreferrer" size="2">
          {t('graph.code.open')} ↗
        </Link>
      ) : null}
    </Flex>
  );
}
