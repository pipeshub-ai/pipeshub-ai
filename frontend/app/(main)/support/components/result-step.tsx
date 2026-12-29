'use client';

import { useEffect, useRef, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Flex, Grid, Heading, Text } from '@radix-ui/themes';
import { IconButton } from '@/app/components/ui/icon-button';
import { Button } from '@/app/components/ui/button';
import { Card } from '@/app/components/ui/card';
import { IconSwap } from '@/app/components/ui/icon-swap';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import type { SupportRequestResult } from '../types';
import { buildMailto, copyText } from '../utils';

export interface MailDraft {
  to: string;
  subject: string;
  body: string;
}

export type FinishedRequest =
  | { kind: 'saved'; result: SupportRequestResult; mail: MailDraft }
  // Nothing was saved: the hourly limit was reached, or the request could not be sent at all.
  | { kind: 'limit'; mail: MailDraft }
  | { kind: 'unsaved'; mail: MailDraft };

/** Flips to true for a moment after a successful copy. */
function useCopied(): [boolean, (text: string) => Promise<boolean>] {
  const [copied, setCopied] = useState(false);
  const timer = useRef<number | undefined>(undefined);
  useEffect(() => () => window.clearTimeout(timer.current), []);
  const copy = async (text: string) => {
    const ok = await copyText(text);
    if (ok) {
      setCopied(true);
      window.clearTimeout(timer.current);
      timer.current = window.setTimeout(() => setCopied(false), 1500);
    }
    return ok;
  };
  return [copied, copy];
}

export function needsEmailApp(finished: FinishedRequest): boolean {
  return finished.kind !== 'saved' || finished.result.outcome === 'failed' || finished.result.outcome === 'no_smtp';
}

export function SavedView({ result }: { result: SupportRequestResult }) {
  const { t } = useTranslation();
  const [copied, copy] = useCopied();
  const pending = result.outcome === 'pending';

  return (
    <Flex direction="column" align="center" gap="3" py="2" style={{ textAlign: 'center' }}>
      <Flex
        align="center"
        justify="center"
        style={{
          width: 56,
          height: 56,
          borderRadius: '50%',
          background: pending ? 'var(--amber-a3)' : 'var(--accent-a3)',
        }}
      >
        <MaterialIcon
          name={pending ? 'schedule' : 'mark_email_read'}
          size={28}
          color={pending ? 'var(--amber-11)' : 'var(--accent-11)'}
        />
      </Flex>
      <Heading as="h2" size="4" weight="medium" aria-hidden="true">
        {pending ? t('support.result.pendingTitle') : t('support.result.sentTitle')}
      </Heading>
      <Text size="2" style={{ color: 'var(--text-secondary)', maxWidth: 440 }}>
        {pending
          ? t('support.result.pendingBody', { email: result.supportEmail })
          : t('support.result.sentBody')}
      </Text>
      <Flex
        align="center"
        justify="between"
        gap="3"
        mt="2"
        style={{
          width: '100%',
          maxWidth: 440,
          boxSizing: 'border-box',
          padding: 'var(--space-2) var(--space-3)',
          borderRadius: 'var(--radius-3)',
          border: '1px dashed var(--accent-7)',
          background: 'var(--accent-a2)',
          textAlign: 'left',
        }}
      >
        <Box>
          <Text as="div" size="1" style={{ color: 'var(--text-secondary)' }}>
            {t('support.result.referenceLabel')}
          </Text>
          <Text as="div" size="4" weight="medium" style={{ fontFamily: 'var(--code-font-family)', letterSpacing: 1 }}>
            {result.reference}
          </Text>
        </Box>
        <IconButton
          intent="accent"
          size="md"
          aria-label={t('support.result.copyReference')}
          onClick={() => void copy(result.reference)}
        >
          <IconSwap from="content_copy" to="check" swapped={copied} size={18} />
        </IconButton>
      </Flex>
      <Text size="1" style={{ color: 'var(--text-secondary)' }}>
        {t('support.result.quote')}
      </Text>
    </Flex>
  );
}

/**
 * The ready-made email, for a dialog's body and footer; null while there is none. `fileCount` is the files picked in
 * the form: an email app link cannot carry them.
 */
export function useEmailApp(
  mail: MailDraft | null,
  fileCount: number,
  onDone: () => void,
): { body: ReactNode; footer: ReactNode } | null {
  const { t } = useTranslation();
  const [copied, copy] = useCopied();
  const [copyFailed, setCopyFailed] = useState(false);
  const bodyRef = useRef<HTMLPreElement>(null);
  if (!mail) return null;
  const mailto = buildMailto(mail.to, mail.subject, mail.body);

  const copyMessage = async () => {
    const ok = await copy(`${mail.subject}\n\n${mail.body}`);
    setCopyFailed(!ok);
    if (!ok && bodyRef.current) {
      const range = document.createRange();
      range.selectNodeContents(bodyRef.current);
      const selection = window.getSelection();
      selection?.removeAllRanges();
      selection?.addRange(range);
    }
  };

  const body = (
    <Flex direction="column" gap="3">
      <Card padding="none" surface="subtle" style={{ overflow: 'hidden' }}>
        <Grid columns="72px 1fr" gapX="3" gapY="1" p="3" style={{ borderBottom: '1px solid var(--border-subtle)' }}>
          <Text size="1" style={{ color: 'var(--text-secondary)' }}>
            {t('support.email.to')}
          </Text>
          <Text size="1" weight="medium" style={{ overflowWrap: 'anywhere' }}>
            {mail.to}
          </Text>
          <Text size="1" style={{ color: 'var(--text-secondary)' }}>
            {t('support.email.subject')}
          </Text>
          <Text size="1" weight="medium" style={{ overflowWrap: 'anywhere' }}>
            {mail.subject}
          </Text>
        </Grid>
        <pre
          ref={bodyRef}
          style={{
            margin: 0,
            padding: 12,
            whiteSpace: 'pre-wrap',
            overflowWrap: 'anywhere',
            fontFamily: 'var(--code-font-family)',
            fontSize: 'var(--font-size-1)',
            lineHeight: '18px',
            color: 'var(--text-primary)',
            maxHeight: 220,
            overflowY: 'auto',
          }}
        >
          {mail.body}
        </pre>
      </Card>
      {mailto.shortened && (
        <Text size="1" style={{ color: 'var(--text-secondary)' }}>
          {t('support.email.shortened')}
        </Text>
      )}
      {fileCount > 0 && (
        <Flex gap="2" align="start" style={{ color: 'var(--amber-11)' }}>
          <MaterialIcon name="attach_file" size={14} style={{ marginTop: 2 }} />
          <Text size="1">{t('support.email.attachFiles', { count: fileCount })}</Text>
        </Flex>
      )}
      {copyFailed && (
        <Text size="1" role="status" style={{ color: 'var(--text-secondary)' }}>
          {t('support.email.copyFallback')}
        </Text>
      )}
    </Flex>
  );

  const footer = (
    <>
      <Button intent="quiet" type="button" onClick={onDone} style={{ marginInlineEnd: 'auto' }}>
        {t('support.result.done')}
      </Button>
      <Button intent="secondary" type="button" onClick={() => void copyMessage()}>
        <IconSwap from="content_copy" to="check" swapped={copied} size={18} />
        {copied ? t('support.email.copied') : t('support.email.copy')}
      </Button>
      <Button asChild>
        <a href={mailto.href}>
          <MaterialIcon name="open_in_new" size={18} />
          {t('support.email.open')}
        </a>
      </Button>
    </>
  );

  return { body, footer };
}
