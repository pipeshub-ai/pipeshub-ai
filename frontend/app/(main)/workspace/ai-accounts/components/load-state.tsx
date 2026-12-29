'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { Notice } from '@/app/components/ui/notice';
import type { AccountsError } from '../types';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';

export type Load<T> =
  | { status: 'loading' }
  | { status: 'ready'; data: T }
  | { status: 'error'; error: AccountsError };

/** The sentence for a failed read: "try again" for an outage, never "nothing here". */
export function errorCopyKey(error: AccountsError): string {
  switch (error.kind) {
    case 'unavailable':
      return 'aiAccounts.common.unavailable';
    case 'forbidden':
      return 'aiAccounts.common.adminOnly';
    case 'not_found':
      return 'aiAccounts.common.notFound';
    case 'conflict':
      return 'aiAccounts.common.conflict';
    case 'invalid':
    case 'failed':
      return 'aiAccounts.common.failed';
  }
}

/** Loading and failure states of one section; `children` renders only when ready. */
export function LoadState<T>({
  load,
  unavailableKey,
  onRetry,
  children,
}: {
  load: Load<T>;
  /** The section's own "can't be reached" sentence. */
  unavailableKey?: string;
  onRetry: () => void;
  children: (data: T) => React.ReactNode;
}) {
  const { t } = useTranslation();
  if (load.status === 'loading') {
    return <ListSkeleton variant="two-line" count={2} statusLabel={t('aiAccounts.common.loading')} />;
  }
  if (load.status === 'error') {
    const key =
      load.error.kind === 'unavailable' && unavailableKey ? unavailableKey : errorCopyKey(load.error);
    // The server's own reason first (these calls are quiet, so nothing else shows it), else the section's copy.
    const { message, requestId } = load.error;
    return (
      <Notice
        tone="danger"
        role="alert"
        action={
          load.error.kind !== 'forbidden' && (
            <Button intent="secondary" size="sm" type="button" onClick={onRetry}>
              {t('aiAccounts.common.tryAgain')}
            </Button>
          )
        }
      >
        {message || t(key)}
        {requestId && (
          <Text as="p" size="1" mt="1" data-testid="load-error-reference">
            {t('aiAccounts.common.reference', { id: requestId })}
          </Text>
        )}
      </Notice>
    );
  }
  return <div className="enter-fade">{children(load.data)}</div>;
}

/** A date as the reader's locale writes it. */
export function formatAccountDate(iso: string, language: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  try {
    return new Intl.DateTimeFormat(language, { dateStyle: 'medium' }).format(date);
  } catch {
    return date.toISOString().slice(0, 10);
  }
}
