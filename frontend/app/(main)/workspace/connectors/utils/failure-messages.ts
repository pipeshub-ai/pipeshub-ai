import { isAxiosError } from 'axios';
import { getUserFacingErrorMessage, isProcessedError } from '@/lib/api/api-error';
import {
  asSentence,
  describeFailure,
  errorToastIdOf,
  hasSucceededSince,
  isUntoldFailure,
  noteFailure,
  takeFailure,
} from '@/lib/api/error-description';
import { toastApiFailure } from '@/lib/api/error-toast';
import { toast } from '@/lib/store/toast-store';

/** One item of a batch that failed, with the error its request rejected with. */
export interface ItemFailure {
  id: string;
  error: unknown;
}

/**
 * Some items of a batch failed. Keeps each one's error, so the reason the
 * server gave for each is not reduced to "one or more failed".
 */
export class ItemFailuresError extends Error {
  readonly failures: ItemFailure[];

  constructor(message: string, failures: ItemFailure[]) {
    super(message);
    this.name = 'ItemFailuresError';
    this.failures = failures;
  }
}

/** The failed items of an `allSettled` over `ids`, in the same order. */
export function failuresOf(ids: string[], results: PromiseSettledResult<unknown>[]): ItemFailure[] {
  return results.flatMap((result, i) =>
    result.status === 'rejected' ? [{ id: ids[i], error: result.reason }] : []
  );
}

/** The id under which a refresh-all failure names the connector lists (never an instance id). */
export const CONNECTOR_LISTS_ITEM = '__connector-lists__';

/**
 * Refresh all: the connector lists, then every instance, even when the lists
 * did not load. When both fail, the lists' failure joins the instances' as one
 * more item (`CONNECTOR_LISTS_ITEM`), so neither reason is lost.
 */
export async function refreshListsThenInstances(
  refreshLists: () => Promise<void>,
  refreshInstances: () => Promise<void>
): Promise<void> {
  const listFailure = await refreshLists().then(
    () => undefined,
    (error: unknown) => ({ error })
  );
  try {
    await refreshInstances();
  } catch (error) {
    if (listFailure && error instanceof ItemFailuresError) {
      throw new ItemFailuresError(error.message, [
        { id: CONNECTOR_LISTS_ITEM, error: listFailure.error },
        ...error.failures,
      ]);
    }
    throw error;
  }
  if (listFailure) throw listFailure.error;
}

/**
 * The toast for a failed batch. One reason (one item, or every item refused
 * for the same reason): `toastApiFailure`, so the API client's toast takes the
 * title and keeps the reason and reference. Different reasons: one line per
 * item, named by `nameOf`. Any other error goes to `toastApiFailure` as is.
 * An item whose request has succeeded since (a poll, a card's own refresh) is
 * left out. The notice ends once every request it tells of has succeeded.
 */
export function toastItemFailures(
  error: unknown,
  title: string,
  nameOf: (id: string) => string,
  fallback?: string
): string | undefined {
  if (!(error instanceof ItemFailuresError)) return toastApiFailure(error, title, fallback);
  const told = error.failures.filter((f) => !isUntoldFailure(f.error) && !hasSucceededSince(f.error));
  if (told.length === 0) return undefined;
  // As in `describeFailure`: only a server's answer brings its own words; an
  // error our code raised shows the fallback.
  const reasons = told.map((f) => {
    const fromServer = isProcessedError(f.error) || isAxiosError(f.error);
    return asSentence(fromServer ? getUserFacingErrorMessage(f.error, fallback ?? title) : (fallback ?? title));
  });
  if (new Set(reasons).size === 1) {
    const shared = toastApiFailure(told[0].error, title, fallback);
    // The others may have a notice of their own (another kind of failure, the same words) or none (a quiet request).
    for (const { error: other } of shared ? told.slice(1) : []) {
      if (errorToastIdOf(other) !== shared) noteFailure(shared!, takeFailure(other), toast.dismiss);
    }
    return shared;
  }
  // One line per reason, naming every item that failed for it, so many items that
  // share a few reasons do not repeat each reason once per item.
  const namesByReason = new Map<string, string[]>();
  told.forEach((f, i) => {
    const names = namesByReason.get(reasons[i]) ?? [];
    names.push(nameOf(f.id));
    namesByReason.set(reasons[i], names);
  });
  // Each request already has the API client's notice, and an error is never replaced: this one says them all.
  // A notice that also tells of another request (the same words) stays.
  const failures = told.map((f) => takeFailure(f.error));
  const id = toast.error(title, {
    description: Array.from(namesByReason, ([reason, names]) => `${names.join(', ')}: ${reason}`).join('\n'),
    showCloseButton: true,
  });
  for (const failure of failures) noteFailure(id, failure, toast.dismiss);
  return id;
}

/**
 * The reason and reference the server gave for a failed request, for a line
 * shown inline; empty when it gave none a person can read. Only an answer from
 * the server counts: an error thrown by our own code or by the HTTP client
 * ("timeout of 300000ms exceeded") is not shown. `refusalsOnly` keeps it to a
 * 4xx, for a line that already says what to do after a server failure.
 */
export function serverReason(error: unknown, { refusalsOnly = false }: { refusalsOnly?: boolean } = {}): string {
  if (!isProcessedError(error) || isUntoldFailure(error)) return '';
  const status = error.statusCode ?? 0;
  if (refusalsOnly && (status < 400 || status >= 500)) return '';
  return describeFailure(error);
}

/** An inline failure line: our own sentence, then the server's reason and reference when it gave one. */
export function withServerReason(sentence: string, error: unknown): string {
  const detail = serverReason(error);
  return detail ? `${sentence} ${detail}` : sentence;
}
