import { i18n } from '@/lib/i18n';
import type { TurnDates } from '@/chat/types';
import { toApiDates, useComposerFiltersStore } from '../stores/composer-filters-store';

const DATE_CODE = 'turn_dates_invalid';
// The field-named message the chat routes answer 400 with ("createdAfter cannot be in the future.").
const DATE_MESSAGE = /^(created|modified)(after|before)\b/i;
const FUTURE = /future/i;

interface RefusalLike {
  message?: unknown;
  code?: unknown;
  reasonCode?: unknown;
  status?: unknown;
  serverText?: unknown;
  serverMessage?: unknown;
}

/**
 * The words for a turn the server refused because of its date filter, or null when the failure is something else.
 * It reads the status and the field-named message of the 400 (a stream refused before its first frame), or the
 * durable run's own code `turn_dates_invalid`. Never the server's text itself: it names a field, not what to do.
 */
export function dateRefusalOf(error: unknown): string | null {
  if (!error || typeof error !== 'object') return null;
  const e = error as RefusalLike;
  const codes = [e.code, e.reasonCode].filter((c): c is string => typeof c === 'string').map((c) => c.toLowerCase());
  const said = [e.serverMessage, e.message].find((m): m is string => typeof m === 'string' && DATE_MESSAGE.test(m.trim()));
  const byCode = codes.some((c) => c === DATE_CODE || c.endsWith(`_${DATE_CODE}`));
  const byMessage = said !== undefined && (e.status === undefined || e.status === 400);
  if (!byCode && !byMessage) return null;
  return FUTURE.test(said ?? '') ? i18n.t('chat.composerFilters.dateRefusedFuture') : i18n.t('chat.composerFilters.dateRefused');
}

/**
 * A turn the server refused over its date filter: the composer's date chip and the popover say so, beside the failed
 * row, until the date is changed or cleared. Returns the words for the row, or null for any other failure.
 * `sent` is the date the failed request carried: only the conversation that sent it, and only while it still holds
 * that date, is marked, so a date changed while the request was out (or another chat's) never reads as refused.
 */
export function noteDateRefusal(slotId: string, error: unknown, sent: TurnDates | undefined): string | null {
  const words = dateRefusalOf(error);
  if (!words) return null;
  const filters = useComposerFiltersStore.getState();
  const now = toApiDates(filters.bySlot[slotId]?.date);
  if (sameDates(now, sent ?? {})) filters.markDateRefused(slotId, words);
  return words;
}

const DATE_KEYS = ['createdAfter', 'createdBefore', 'modifiedAfter', 'modifiedBefore'] as const;
const sameDates = (a: TurnDates, b: TurnDates): boolean =>
  Object.keys(a).length > 0 && DATE_KEYS.every((k) => (a[k] ?? undefined) === (b[k]?.trim() || undefined));
