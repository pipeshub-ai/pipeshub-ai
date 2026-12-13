import type { TFunction } from 'i18next';
import { asSentence } from '@/lib/api/error-description';
import type { BulkFailure } from './api';

/** People named per reason, and reasons listed, before the rest become "and N more". */
const MAX_NAMES_PER_REASON = 3;
const MAX_REASONS = 3;

/**
 * One line for every failure of a bulk action, for a single toast: people
 * refused for the same reason share it ("ana@x.io, bo@x.io: Admin access
 * required."), so ten refusals do not become ten toasts or a wall of text.
 * A failure without a readable reason gets the generic sentence.
 */
export function describeBulkFailures(
  failures: BulkFailure[],
  nameOf: (id: string) => string,
  t: TFunction
): string {
  const generic = t('errorToast.somethingWentWrongDescription');
  const byReason = new Map<string, string[]>();
  for (const { id, message } of failures) {
    const reason = message ? asSentence(message) : generic;
    byReason.set(reason, [...(byReason.get(reason) ?? []), nameOf(id)]);
  }

  const groups = [...byReason.entries()];
  const lines = groups.slice(0, MAX_REASONS).map(([reason, names]) => {
    const shown = names.slice(0, MAX_NAMES_PER_REASON).join(', ');
    const hidden = names.length - MAX_NAMES_PER_REASON;
    const who = hidden > 0 ? `${shown} ${t('workspace.users.bulk.andMore', { count: hidden })}` : shown;
    return `${who}: ${reason}`;
  });
  const unlisted = groups.slice(MAX_REASONS).reduce((n, [, names]) => n + names.length, 0);
  if (unlisted > 0) lines.push(asSentence(t('workspace.users.bulk.andMore', { count: unlisted })));
  return lines.join(' ');
}
