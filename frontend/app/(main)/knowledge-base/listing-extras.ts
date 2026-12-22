/**
 * Extra listing parameters an edition registers (see `useListingExtraKeys` in `@/config`; this edition registers none).
 * Every function here takes the names in use as an argument, and with none given accepts none.
 *
 * They ride in `filter.extra` as plain strings. Only registered names are ever read from the URL, written to it or sent
 * to the listing, and a name the listing itself uses is never accepted, so an extra can add a parameter but never
 * replace or inject one of the listing's own.
 */
export type ListingExtras = Record<string, string>;

/** Longest value an extra parameter may carry (a comma list of ids). */
export const MAX_EXTRA_VALUE_LENGTH = 1000;

/** Every name the listing reads or writes itself, in the URL or in a request. An extra can never take one of these. */
export const BUILT_IN_LISTING_PARAMS: ReadonlySet<string> = new Set([
  // URL
  'view', 'nodeType', 'nodeId', 'kbId', 'folderId', 'page', 'search', 'sortField', 'sortOrder',
  'recordTypes', 'indexingStatus', 'sizeRanges', 'connectorIds', 'authorIds', 'modifierIds', 'origins',
  'createdAfter', 'createdBefore', 'createdDateType', 'updatedAfter', 'updatedBefore', 'updatedDateType',
  // request
  'cursor', 'limit', 'include', 'q', 'nodeTypes', 'size', 'createdAt', 'updatedAt', 'sortBy', 'flattened',
  'onlyContainers', 'parentId', 'kbIds',
]);

/** The names an edition may use: registered, well formed, and not one of the listing's own. */
export function usableExtraKeys(keys: readonly string[] = []): string[] {
  return keys.filter((key) => /^[A-Za-z][A-Za-z0-9]{0,63}$/.test(key) && !BUILT_IN_LISTING_PARAMS.has(key));
}

/** The registered extras in `bag`, with non-empty string values only; undefined when none. */
export function pickExtras(bag: unknown, keys?: readonly string[]): ListingExtras | undefined {
  if (!bag || typeof bag !== 'object') return undefined;
  const out: ListingExtras = {};
  for (const key of usableExtraKeys(keys)) {
    const value = (bag as Record<string, unknown>)[key];
    if (typeof value === 'string' && value !== '' && value.length <= MAX_EXTRA_VALUE_LENGTH) out[key] = value;
  }
  return Object.keys(out).length > 0 ? out : undefined;
}

/** The registered extras the URL carries. */
export function parseExtras(searchParams: URLSearchParams, keys?: readonly string[]): ListingExtras | undefined {
  const raw: Record<string, string> = {};
  for (const key of usableExtraKeys(keys)) {
    const value = searchParams.get(key);
    if (value) raw[key] = value;
  }
  return pickExtras(raw, keys);
}

/** Writes the extras into URL params, never over a param already there. */
export function serializeExtras(bag: unknown, params: Record<string, string>, keys?: readonly string[]): void {
  const extras = pickExtras(bag, keys) ?? {};
  for (const [key, value] of Object.entries(extras)) {
    if (!(key in params)) params[key] = value;
  }
}

/** The extras as request parameters. Spread BEFORE the listing's own, which therefore win. */
export function extraRequestParams(bag: unknown, keys?: readonly string[]): ListingExtras {
  return pickExtras(bag, keys) ?? {};
}

/** A stable string for memo and compare keys: equal bags give equal keys whatever their order. */
export function extrasKey(bag: unknown): string {
  if (!bag || typeof bag !== 'object') return '';
  const entries = Object.entries(bag as Record<string, unknown>).filter(([, v]) => typeof v === 'string' && v !== '');
  // Each key and value is escaped by the encoding, so two different bags never give one string (`a&b=c` is not two entries).
  return entries.length === 0 ? '' : JSON.stringify(entries.sort(([a], [b]) => (a < b ? -1 : 1)));
}

/** What a listing says about the extras that were active when it failed or answered, or null to say nothing. */
export interface ListingExtraNotice {
  /** `restart`: go back to the first page; `show`: this is the error to show. */
  action: 'restart' | 'show';
  message: string;
  /** For `show`: whether asking again can help, so the error offers Retry. */
  retryable?: boolean;
}

