'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Code, Dialog, Flex, Text } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Button } from '@/app/components/ui/button';
import { Card } from '@/app/components/ui/card';
import { CopyButton } from '@/app/components/ui/copy-button';
import { Notice } from '@/app/components/ui/notice';
import { CopyField, FormField, useCopyFailedToast } from '../../components';
import { getApiBaseUrl } from '@/lib/utils/api-base-url';

export const TRIGGER_TOKEN_HEADER = 'X-PipesHub-Trigger-Token';

/** What a webhook schedule's creation answered once: a signing key (the default, TR-04) or a token. */
export interface WebhookCredential {
  scheduleId: string;
  kind: 'signature' | 'token';
  value: string;
}

/** A shell example of one signed call: the timestamp and an HMAC-SHA256 of "<timestamp>.<body>". */
export function signingExample(url: string): string {
  return [
    `body='{"hello":"world"}'`,
    'ts=$(date +%s)',
    `sig=$(printf '%s.%s' "$ts" "$body" | openssl dgst -sha256 -hmac "$SECRET" -hex | cut -d' ' -f2)`,
    `curl -X POST '${url}' \\`,
    `  -H "X-PipesHub-Timestamp: $ts" -H "X-PipesHub-Signature: v1=$sig" \\`,
    `  -H 'Content-Type: application/json' --data "$body"`,
  ].join('\n');
}

export function webhookUrl(scheduleId: string): string {
  const base = getApiBaseUrl() || (typeof window !== 'undefined' ? window.location.origin : '');
  return `${base.replace(/\/$/, '')}/api/v1/agent-harness/triggers/${encodeURIComponent(scheduleId)}/webhook`;
}

/**
 * A webhook schedule's secret, shown once: the page drops it when this closes
 * (the parent clears it). A signed webhook's key comes with how to sign a call;
 * a token says which header carries it.
 */
export function WebhookSecretDialog({
  secret,
  onClose,
}: {
  secret: WebhookCredential | null;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const onCopied = useCopyFailedToast();

  const url = secret ? webhookUrl(secret.scheduleId) : '';
  const signed = secret?.kind === 'signature';
  const example = signed ? signingExample(url) : '';

  return (
    <AppDialog
      open={secret !== null}
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
      title={t('schedules.webhook.title')}
      width="lg"
      aria-describedby="webhook-secret-once"
      data-webhook-auth={secret?.kind}
      footer={
        <Dialog.Close>
          <Button type="button">{t('schedules.webhook.done')}</Button>
        </Dialog.Close>
      }
    >
      {secret && (
        <Flex direction="column" gap="4" style={{ minWidth: 0 }}>
          <Notice id="webhook-secret-once" tone="warning" role="note">
            {t(signed ? 'schedules.webhook.signedShownOnce' : 'schedules.webhook.shownOnce')}
          </Notice>
          <FormField label={t('schedules.webhook.url')}>
            <CopyField value={url} copyLabel={t('schedules.webhook.copyUrl')} />
          </FormField>
          <FormField label={t('schedules.webhook.secret')}>
            <CopyField value={secret.value} copyLabel={t('schedules.webhook.copySecret')} />
          </FormField>
          {signed ? (
            <Flex direction="column" gap="2" style={{ minWidth: 0 }}>
              <Text size="2" style={{ color: 'var(--text-secondary)' }}>
                {t('schedules.webhook.signHowTo')}
              </Text>
              <Card padding="sm" surface="subtle" style={{ display: 'flex', alignItems: 'flex-start', gap: 'var(--space-2)' }}>
                <Box
                  role="region"
                  tabIndex={0}
                  aria-label={t('schedules.webhook.example')}
                  style={{ flex: 1, minWidth: 0, overflowX: 'auto' }}
                >
                  <pre style={{ margin: 0, fontSize: 'var(--font-size-1)', lineHeight: 1.5, whiteSpace: 'pre', fontFamily: 'var(--code-font-family)' }}>
                    {example}
                  </pre>
                </Box>
                <CopyButton type="button" text={example} label={t('schedules.webhook.copyExample')} onCopied={onCopied} />
              </Card>
            </Flex>
          ) : (
            <Text size="2" style={{ color: 'var(--text-secondary)' }}>
              {t('schedules.webhook.howTo')} <Code>{TRIGGER_TOKEN_HEADER}</Code>
            </Text>
          )}
        </Flex>
      )}
    </AppDialog>
  );
}
