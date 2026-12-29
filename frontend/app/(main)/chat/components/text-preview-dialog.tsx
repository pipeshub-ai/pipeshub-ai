'use client';

import React, { useCallback, useEffect, useRef, useState } from 'react';
import { VisuallyHidden } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Button } from '@/app/components/ui/button';
import { IconSwap } from '@/app/components/ui/icon-swap';
import { Notice } from '@/app/components/ui/notice';
import { useCopyText } from '@/lib/hooks/use-copy-text';
import { useTranslation } from 'react-i18next';
import { formatPasteCount } from '../utils/paste-attachment';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';

interface TextPreviewDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: string;
  /** Lazily invoked once when the dialog first opens; the result is cached for the component's lifetime. */
  loadText: () => Promise<string>;
  /** When provided, shows a "Show in text field" action that hands the loaded text back to the caller. */
  onShowInTextField?: (text: string) => void;
}

/**
 * Read-only reader for a pasted-text (or uploaded .txt) attachment: the whole text, wrapped and monospaced,
 * with copy and close. Used both pre-send (composer chip, with `onShowInTextField`) and post-send
 * (sent-message attachment chip, read-only). Closing hands focus back to whatever opened it.
 */
export function TextPreviewDialog({
  open,
  onOpenChange,
  title,
  loadText,
  onShowInTextField,
}: TextPreviewDialogProps) {
  const { t } = useTranslation();
  const [text, setText] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const { copied, copy } = useCopyText();
  const [copyFailed, setCopyFailed] = useState(false);
  // The element that had focus when the reader opened (its chip): focus goes back there on close.
  const openerRef = useRef<HTMLElement | null>(null);
  if (open && openerRef.current === null && typeof document !== 'undefined') {
    const active = document.activeElement;
    openerRef.current = active instanceof HTMLElement && active !== document.body ? active : null;
  }

  useEffect(() => {
    // Closing while a load is in flight cancels it, so `loading` has to be
    // released here — the cancelled promise's `finally` deliberately skips it,
    // and a stale `true` would make the guard below refuse the next load.
    if (!open) {
      setLoading(false);
      return;
    }
    if (text !== null || loading) return;
    let cancelled = false;
    setLoading(true);
    setError(null);
    loadText()
      .then((result) => {
        if (!cancelled) setText(result);
      })
      .catch((err: unknown) => {
        if (!cancelled) {
          setError(
            (err as { message?: string })?.message ??
              t('chat.attachments.previewLoadFailed', { defaultValue: 'Failed to load content' }),
          );
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [open]);

  const handleCopy = () => {
    if (text !== null) void copy(text).then((ok) => setCopyFailed(!ok));
  };

  const handleShowInTextField = useCallback(() => {
    if (text === null || !onShowInTextField) return;
    onShowInTextField(text);
    onOpenChange(false);
  }, [text, onShowInTextField, onOpenChange]);

  const meta =
    text !== null
      ? t('chat.attachments.pasteMeta', {
          defaultValue: '{{count}} lines · {{chars}} chars',
          defaultValue_one: '{{count}} line · {{chars}} chars',
          count: text.split('\n').length,
          chars: formatPasteCount(text.length),
        })
      : '';
  const copyFailedLabel = t('chat.attachments.copyFailed', { defaultValue: "Couldn't copy the text" });
  const copiedLabel = t('chat.attachments.copied', { defaultValue: 'Copied' });

  return (
    <AppDialog
      open={open}
      onOpenChange={onOpenChange}
      width="lg"
      title={title}
      description={meta}
      closeButton
      onCloseAutoFocus={(event) => {
        const opener = openerRef.current;
        openerRef.current = null;
        if (opener?.isConnected) {
          event.preventDefault();
          opener.focus();
        }
      }}
      footer={
        <>
          {onShowInTextField && (
            <Button intent="secondary" icon="text_fields" disabled={text === null} onClick={handleShowInTextField}>
              {t('chat.attachments.showInTextField', { defaultValue: 'Show in text field' })}
            </Button>
          )}
          <Button intent={copyFailed ? 'dangerQuiet' : 'secondary'} disabled={text === null} onClick={handleCopy}>
            <IconSwap from="content_copy" to="check" swapped={copied} size={18} />
            {copied ? copiedLabel : copyFailed ? copyFailedLabel : t('chat.attachments.copyText', { defaultValue: 'Copy to clipboard' })}
          </Button>
          {/* Announces the copy result once, politely. */}
          <VisuallyHidden>
            <span aria-live="polite">{copied ? copiedLabel : copyFailed ? copyFailedLabel : ''}</span>
          </VisuallyHidden>
        </>
      }
    >
      {loading && (
        <ListSkeleton
          variant="sidebar-row"
          rowHeight={24}
          count={10}
          statusLabel={t('chat.attachments.loadingPreview', { defaultValue: 'Loading…' })}
        />
      )}
      {!loading && error && (
        <Notice tone="danger" role="alert">
          {error}
        </Notice>
      )}
      {!loading && !error && text !== null && (
        <pre
          className="enter-fade"
          style={{
            margin: 0,
            fontFamily: 'var(--code-font-family, monospace)',
            fontSize: 'calc(var(--font-size-1) + var(--space-1) / 4)',
            lineHeight: 'var(--line-height-2)',
            color: 'var(--text-primary)',
            whiteSpace: 'pre-wrap',
            wordBreak: 'break-word',
          }}
        >
          {text}
        </pre>
      )}
    </AppDialog>
  );
}
