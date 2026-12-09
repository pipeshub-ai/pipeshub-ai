/**
 * How the quiet-call pages word a failure: the server's own reason when it
 * sent one a person can read, else the page's copy, and the reference the
 * server logged the failure under so it can be quoted to support.
 */
import type { TFunction } from 'i18next';
import { isAccountsError, toAccountsError } from './api';

/** `sentence`, followed by "Reference: …" when the server gave one. */
export function withReference(t: TFunction, sentence: string, requestId?: string | null): string {
  return requestId ? `${sentence} ${t('aiAccounts.common.reference', { id: requestId })}` : sentence;
}

/** The sentence for a failed call: the server's reason when it gave one, else `fallback`, with its reference. */
export function failureText(t: TFunction, caught: unknown, fallback: string): string {
  const failure = isAccountsError(caught) ? caught : toAccountsError(caught);
  return withReference(t, failure?.message || fallback, failure?.requestId);
}
