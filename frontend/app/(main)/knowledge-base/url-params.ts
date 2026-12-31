/**
 * URL parameter serialization/deserialization for knowledge-base page filters.
 *
 * Persists filter, sort, pagination, and search state in URL query params
 * so that links can be shared and reopened with the same view state.
 */

import { ALL_RECORDS_SORT_FIELDS, SORT_FIELDS } from './types';
import type {
  KnowledgeBaseFilter,
  SortConfig,
  SortField,
  AllRecordsFilter,
  AllRecordsSortConfig,
  AllRecordsSortField,
  RecordType,
  IndexingStatus,
  SizeRange,
  DateFilterType,
  NodeOrigin,
} from './types';
import { RECORD_TYPES } from '@/lib/utils/record-type-labels';
import { useKnowledgeBaseStore } from './store';
import { parseExtras, serializeExtras } from './listing-extras';

// URL param keys
/** The URL parameter that carries the Author filter. */
export const PARAM_AUTHOR_IDS = 'authorIds';

/** The URL parameter that carries the Last modified by filter. */
export const PARAM_MODIFIER_IDS = 'modifierIds';

const PARAM = {
  RECORD_TYPES: 'recordTypes',
  INDEXING_STATUS: 'indexingStatus',
  SIZE_RANGES: 'sizeRanges',
  CONNECTOR_IDS: 'connectorIds',
  AUTHOR_IDS: PARAM_AUTHOR_IDS,
  MODIFIER_IDS: PARAM_MODIFIER_IDS,
  ORIGINS: 'origins',
  CREATED_AFTER: 'createdAfter',
  CREATED_BEFORE: 'createdBefore',
  CREATED_DATE_TYPE: 'createdDateType',
  UPDATED_AFTER: 'updatedAfter',
  UPDATED_BEFORE: 'updatedBefore',
  UPDATED_DATE_TYPE: 'updatedDateType',
  SORT_FIELD: 'sortField',
  SORT_ORDER: 'sortOrder',
  CURSOR: 'cursor',
  LIMIT: 'limit',
  SEARCH: 'search',
} as const;

// Defaults — values matching these are omitted from the URL
const DEFAULTS = {
  SORT_FIELD: 'updatedAt' as const,
  SORT_ORDER: 'desc' as const,
  LIMIT: 50,
};

// Valid enum values for parsing
const VALID_RECORD_TYPES = new Set<string>([...RECORD_TYPES, 'EMAIL']);
/** Must match `IndexingStatus` in ./types — used so URL round-trip keeps filter state */
const VALID_INDEXING_STATUS = new Set<string>([
  'COMPLETED',
  'IN_PROGRESS',
  'FAILED',
  'FILE_TYPE_NOT_SUPPORTED',
  'NOT_STARTED',
  'AUTO_INDEX_OFF',
  'QUEUED',
  'EMPTY',
  'PAUSED',
  'ENABLE_MULTIMODAL_MODELS',
  'SKIPPED',
  'PASSWORD_PROTECTED',
]);
const VALID_SIZE_RANGES = new Set<string>(['lt1mb', '1to10mb', '10to100mb']);
const VALID_ORIGINS = new Set<string>(['COLLECTION', 'CONNECTOR']);
const VALID_DATE_TYPES = new Set<string>(['on', 'between', 'before', 'after']);
const VALID_SORT_FIELDS = new Set<string>(SORT_FIELDS);
/** Older links name the type sort `nodeType`, which the API refuses; they still open sorted by type. */
const LEGACY_SORT_FIELDS = new Map<string, SortField>([['nodeType', 'type']]);
const VALID_ALL_RECORDS_SORT_FIELDS = new Set<string>(ALL_RECORDS_SORT_FIELDS);

// ============================================================================
// Helpers
// ============================================================================

/** Split comma-separated string and filter by valid values */
function parseCommaSeparated<T extends string>(value: string | null, validSet: Set<string>): T[] | undefined {
  if (!value) return undefined;
  const items = value.split(',').filter((v) => validSet.has(v)) as T[];
  return items.length > 0 ? items : undefined;
}

/** Join array to comma-separated string, or return undefined if empty */
function joinArray(arr: string[] | undefined): string | undefined {
  if (!arr || arr.length === 0) return undefined;
  return arr.join(',');
}

/** Max IDs per query (aligned with API guidance). Single ID max length for sanity. */
const MAX_FILTER_IDS = 100;
const MAX_FILTER_ID_LEN = 128;
/** The listing refuses more than 20 author ids (and as many last-editor ids). */
export const MAX_AUTHOR_IDS = 20;

/** The listing's author id format; it refuses the whole request (400) for any other id. */
const AUTHOR_ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,255}$/;

function distinctAuthorIds(value: string | null): string[] {
  if (!value) return [];
  return [...new Set(value.split(',').map((s) => s.trim()).filter((s) => AUTHOR_ID_PATTERN.test(s)))];
}

/** Author ids from the URL: well-formed ones only (a malformed one would fail the listing), distinct, at most 20. */
export function parseAuthorIds(value: string | null): string[] | undefined {
  const ids = distinctAuthorIds(value).slice(0, MAX_AUTHOR_IDS);
  return ids.length > 0 ? ids : undefined;
}

/** True when the URL names more distinct, well-formed author ids than the filter keeps. */
export function authorIdsOverCap(value: string | null): boolean {
  return distinctAuthorIds(value).length > MAX_AUTHOR_IDS;
}

/** Last-editor ids follow the author id format and cap. */
export const parseModifierIds = parseAuthorIds;
export const modifierIdsOverCap = authorIdsOverCap;

/**
 * Parse comma-separated opaque IDs (connector / collection keys).
 * No strict format — server validates; we trim, cap count/length, drop empties.
 */
function parseCommaSeparatedIds(value: string | null, max = MAX_FILTER_IDS): string[] | undefined {
  if (!value) return undefined;
  const items = [...new Set(value
    .split(',')
    .map((s) => s.trim())
    .filter((s) => s.length > 0 && s.length <= MAX_FILTER_ID_LEN))]
    .slice(0, max);
  return items.length > 0 ? items : undefined;
}

/** True for a day that exists, written `YYYY-MM-DD`: the only form the date filter stores and can show. */
function isCalendarDay(value: string): boolean {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
  const date = new Date(`${value}T00:00:00Z`);
  // A day past the end of its month (30 February) is either invalid or moved into the next month.
  return !Number.isNaN(date.getTime()) && date.toISOString().slice(0, 10) === value;
}

/**
 * True when a date filter from the URL has a date and every date it has is a real day. One bad date drops the whole
 * filter: half of a range would narrow the list while its chip shows no date.
 */
function areUsableDates(after: string | null, before: string | null): boolean {
  const dates = [after, before].filter(Boolean);
  return dates.length > 0 && dates.every(isCalendarDay);
}

// ============================================================================
// Serialization (Store → URL params)
// ============================================================================

function serializeCommonFilterParams(
  filter: KnowledgeBaseFilter | AllRecordsFilter,
  params: Record<string, string>
): void {
  const rt = joinArray(filter.recordTypes);
  if (rt) params[PARAM.RECORD_TYPES] = rt;

  const is = joinArray(filter.indexingStatus);
  if (is) params[PARAM.INDEXING_STATUS] = is;

  const au = joinArray(filter.authorIds);
  if (au) params[PARAM.AUTHOR_IDS] = au;

  const mo = joinArray(filter.modifierIds);
  if (mo) params[PARAM.MODIFIER_IDS] = mo;

  if (filter.sizeRange) params[PARAM.SIZE_RANGES] = filter.sizeRange;

  if (filter.createdAfter) params[PARAM.CREATED_AFTER] = filter.createdAfter;
  if (filter.createdBefore) params[PARAM.CREATED_BEFORE] = filter.createdBefore;
  if (filter.createdDateType) params[PARAM.CREATED_DATE_TYPE] = filter.createdDateType;

  if (filter.updatedAfter) params[PARAM.UPDATED_AFTER] = filter.updatedAfter;
  if (filter.updatedBefore) params[PARAM.UPDATED_BEFORE] = filter.updatedBefore;
  if (filter.updatedDateType) params[PARAM.UPDATED_DATE_TYPE] = filter.updatedDateType;
}

function serializeSortParams(
  field: string,
  order: string,
  params: Record<string, string>
): void {
  if (field !== DEFAULTS.SORT_FIELD) params[PARAM.SORT_FIELD] = field;
  if (order !== DEFAULTS.SORT_ORDER) params[PARAM.SORT_ORDER] = order;
}

function serializePaginationParams(
  cursor: string | null,
  limit: number,
  params: Record<string, string>
): void {
  // The cursor *is* the position, so there is no page number to write. Absent
  // means first page, which is why it is dropped rather than defaulted.
  if (cursor) params[PARAM.CURSOR] = cursor;
  if (limit !== DEFAULTS.LIMIT) params[PARAM.LIMIT] = String(limit);
}

/** Serialize collections mode filter/sort/pagination/search to URL param entries */
export function serializeCollectionsParams(
  filter: KnowledgeBaseFilter,
  sort: SortConfig,
  pagination: { cursor: string | null; limit: number },
  searchQuery: string
): Record<string, string> {
  const params: Record<string, string> = {};
  serializeCommonFilterParams({ ...filter, authorIds: undefined, modifierIds: undefined }, params);
  serializeSortParams(sort.field, sort.order, params);
  serializePaginationParams(pagination.cursor, pagination.limit, params);
  if (searchQuery) params[PARAM.SEARCH] = searchQuery;
  return params;
}

/** Serialize all-records mode filter/sort/pagination/search to URL param entries */
export function serializeAllRecordsParams(
  filter: AllRecordsFilter,
  sort: AllRecordsSortConfig,
  pagination: { cursor: string | null; limit: number },
  searchQuery: string,
  /** The extra parameters in use now; defaults to every registered one. */
  extraKeys?: readonly string[]
): Record<string, string> {
  const params: Record<string, string> = {};
  serializeCommonFilterParams(filter, params);

  // Origins is specific to all-records mode
  const ori = joinArray(filter.origins);
  if (ori) params[PARAM.ORIGINS] = ori;

  const conn = joinArray(filter.connectorIds);
  if (conn) params[PARAM.CONNECTOR_IDS] = conn;

  serializeSortParams(sort.field, sort.order, params);
  serializePaginationParams(pagination.cursor, pagination.limit, params);
  if (searchQuery) params[PARAM.SEARCH] = searchQuery;
  // Last, and never over a param already set.
  serializeExtras(filter.extra, params, extraKeys);
  return params;
}

// ============================================================================
// Deserialization (URL params → Store state)
// ============================================================================

function parseCommonFilter(searchParams: URLSearchParams): {
  recordTypes?: RecordType[];
  indexingStatus?: IndexingStatus[];
  authorIds?: string[];
  modifierIds?: string[];
  sizeRange?: SizeRange;
  createdAfter?: string;
  createdBefore?: string;
  createdDateType?: DateFilterType;
  updatedAfter?: string;
  updatedBefore?: string;
  updatedDateType?: DateFilterType;
} {
  const result: Record<string, unknown> = {};

  const recordTypes = parseCommaSeparated<RecordType>(searchParams.get(PARAM.RECORD_TYPES), VALID_RECORD_TYPES);
  if (recordTypes) result.recordTypes = recordTypes;

  const indexingStatus = parseCommaSeparated<IndexingStatus>(searchParams.get(PARAM.INDEXING_STATUS), VALID_INDEXING_STATUS);
  if (indexingStatus) result.indexingStatus = indexingStatus;

  const authorIds = parseAuthorIds(searchParams.get(PARAM.AUTHOR_IDS));
  if (authorIds) result.authorIds = authorIds;

  const modifierIds = parseModifierIds(searchParams.get(PARAM.MODIFIER_IDS));
  if (modifierIds) result.modifierIds = modifierIds;

  const sizeRanges = parseCommaSeparated<SizeRange>(searchParams.get(PARAM.SIZE_RANGES), VALID_SIZE_RANGES);
  if (sizeRanges && sizeRanges.length > 0) result.sizeRange = sizeRanges[0];

  const ca = searchParams.get(PARAM.CREATED_AFTER);
  const cb = searchParams.get(PARAM.CREATED_BEFORE);
  if (areUsableDates(ca, cb)) {
    if (ca) result.createdAfter = ca;
    if (cb) result.createdBefore = cb;
    const cdt = searchParams.get(PARAM.CREATED_DATE_TYPE);
    if (cdt && VALID_DATE_TYPES.has(cdt)) result.createdDateType = cdt as DateFilterType;
  }

  const ua = searchParams.get(PARAM.UPDATED_AFTER);
  const ub = searchParams.get(PARAM.UPDATED_BEFORE);
  if (areUsableDates(ua, ub)) {
    if (ua) result.updatedAfter = ua;
    if (ub) result.updatedBefore = ub;
    const udt = searchParams.get(PARAM.UPDATED_DATE_TYPE);
    if (udt && VALID_DATE_TYPES.has(udt)) result.updatedDateType = udt as DateFilterType;
  }

  return result;
}

/** Parse URL params into collections mode state */
export function parseCollectionsParams(searchParams: URLSearchParams): {
  filter: KnowledgeBaseFilter;
  sort: SortConfig;
  cursor: string | null;
  limit: number;
  searchQuery: string;
} {
  // Collections have no Author or Last modified by filter: an uploaded file has neither edge, so such a link would list nothing.
  const { authorIds: _authorIds, modifierIds: _modifierIds, ...filter } = parseCommonFilter(searchParams) as KnowledgeBaseFilter;

  const sfParam = searchParams.get(PARAM.SORT_FIELD);
  const sfRaw = sfParam && (LEGACY_SORT_FIELDS.get(sfParam) ?? sfParam);
  const sf = sfRaw && VALID_SORT_FIELDS.has(sfRaw) ? (sfRaw as SortField) : DEFAULTS.SORT_FIELD;
  const soRaw = searchParams.get(PARAM.SORT_ORDER);
  const so = soRaw === 'asc' || soRaw === 'desc' ? soRaw : DEFAULTS.SORT_ORDER;

  // Opaque and server-signed: it is passed back untouched, and the server
  // rejects anything it did not issue. Validating its shape here would only
  // duplicate that check, badly.
  const cursor = searchParams.get(PARAM.CURSOR) || null;

  const lmRaw = searchParams.get(PARAM.LIMIT);
  const limit = lmRaw ? Math.max(1, Math.min(200, parseInt(lmRaw, 10) || DEFAULTS.LIMIT)) : DEFAULTS.LIMIT;

  const searchQuery = searchParams.get(PARAM.SEARCH) || '';

  return {
    filter,
    sort: { field: sf, order: so },
    cursor,
    limit,
    searchQuery,
  };
}

/** Parse URL params into all-records mode state */
export function parseAllRecordsParams(searchParams: URLSearchParams, extraKeys?: readonly string[]): {
  filter: AllRecordsFilter;
  sort: AllRecordsSortConfig;
  cursor: string | null;
  limit: number;
  searchQuery: string;
} {
  const commonFilter = parseCommonFilter(searchParams);
  const filter: AllRecordsFilter = { ...commonFilter };

  const origins = parseCommaSeparated<NodeOrigin>(searchParams.get(PARAM.ORIGINS), VALID_ORIGINS);
  if (origins) filter.origins = origins;

  const connectorIds = parseCommaSeparatedIds(searchParams.get(PARAM.CONNECTOR_IDS));
  if (connectorIds) filter.connectorIds = connectorIds;

  const extra = parseExtras(searchParams, extraKeys);
  if (extra) filter.extra = extra;

  const sfRaw = searchParams.get(PARAM.SORT_FIELD);
  const sf = sfRaw && VALID_ALL_RECORDS_SORT_FIELDS.has(sfRaw) ? (sfRaw as AllRecordsSortField) : DEFAULTS.SORT_FIELD;
  const soRaw = searchParams.get(PARAM.SORT_ORDER);
  const so = soRaw === 'asc' || soRaw === 'desc' ? soRaw : DEFAULTS.SORT_ORDER;

  const cursor = searchParams.get(PARAM.CURSOR) || null;

  const lmRaw = searchParams.get(PARAM.LIMIT);
  const limit = lmRaw ? Math.max(1, Math.min(200, parseInt(lmRaw, 10) || DEFAULTS.LIMIT)) : DEFAULTS.LIMIT;

  const searchQuery = searchParams.get(PARAM.SEARCH) || '';

  return {
    filter,
    sort: { field: sf, order: so },
    cursor,
    limit,
    searchQuery,
  };
}

// ============================================================================
// URL Building
// ============================================================================

/** Build a full knowledge-base URL from navigation params + filter params */
export function buildFilterUrl(
  baseParams: Record<string, string>,
  filterParams: Record<string, string>
): string {
  const urlParams = new URLSearchParams();

  // Add base/navigation params first (view, nodeType, nodeId, etc.)
  Object.entries(baseParams).forEach(([key, value]) => {
    if (value) urlParams.set(key, value);
  });

  // Add filter params
  Object.entries(filterParams).forEach(([key, value]) => {
    if (value) urlParams.set(key, value);
  });

  const queryString = urlParams.toString();
  return queryString ? `/knowledge-base?${queryString}` : '/knowledge-base';
}

/**
 * Build a navigation URL that preserves view mode and carries forward
 * current filter/sort/pagination params from the store.
 *
 * @param params - Navigation params (nodeType, nodeId, kbId, etc.)
 * @param isAllRecordsMode - Whether the page is in all-records mode
 * @param debouncedSearchQuery - Debounced collections search query
 * @param debouncedAllRecordsSearchQuery - Debounced all-records search query
 */
export function buildNavUrl(
  params: Record<string, string>,
  isAllRecordsMode: boolean,
  debouncedSearchQuery: string,
  debouncedAllRecordsSearchQuery: string,
  extraKeys?: readonly string[]
): string {
  const baseParams: Record<string, string> = {};
  if (isAllRecordsMode) baseParams.view = 'all-records';
  Object.entries(params).forEach(([key, value]) => {
    if (value) baseParams[key] = value;
  });

  const store = useKnowledgeBaseStore.getState();
  // The cursor is deliberately *not* carried across a navigation: it names a
  // position inside one parent's result set, so replaying it under a different
  // parent is meaningless — and the server rejects it rather than guessing.
  const filterParams = isAllRecordsMode
    ? serializeAllRecordsParams(
        store.allRecordsFilter,
        store.allRecordsSort,
        { cursor: null, limit: store.allRecordsPagination.limit },
        debouncedAllRecordsSearchQuery,
        extraKeys
      )
    : serializeCollectionsParams(
        store.filter,
        store.sort,
        { cursor: null, limit: store.collectionsPagination.limit },
        debouncedSearchQuery
      );

  return buildFilterUrl(baseParams, filterParams);
}

/** Check if a filter object has any active filters */
export function hasFilterParams(filter: KnowledgeBaseFilter | AllRecordsFilter): boolean {
  return Object.keys(filter).length > 0;
}

/** How many records a connector's Overview counted for the link it opened; only that Overview sets it. */
export const PARAM_EXPECTED = 'expected';

export interface OverviewCount {
  count: number;
  connectorIds: string;
  indexingStatus: string;
}

/** The Overview's count and the filter it opened, read once when the page opens (the URL sync drops the param). */
export function parseOverviewCount(searchParams: URLSearchParams): OverviewCount | null {
  const count = Number(searchParams.get(PARAM_EXPECTED));
  if (!Number.isInteger(count) || count <= 0) return null;
  return {
    count,
    connectorIds: searchParams.get('connectorIds') ?? '',
    indexingStatus: searchParams.get('indexingStatus') ?? '',
  };
}

/**
 * True when the list shows fewer records than the Overview counted for the same filter. The Overview counts
 * every record the connector synced; the list holds only those the reader can open.
 */
export function listsFewerThanOverview(
  expected: OverviewCount | null,
  filter: AllRecordsFilter,
  searchQuery: string,
  pagination: { totalItems: number; totalCapped?: boolean } | undefined,
): boolean {
  if (!expected || !pagination || pagination.totalCapped || searchQuery.trim()) return false;
  const { connectorIds, indexingStatus, ...rest } = filter;
  const otherFilters = Object.values(rest).some((v) => (Array.isArray(v) ? v.length > 0 : v != null && v !== ''));
  return (
    !otherFilters &&
    (connectorIds ?? []).join(',') === expected.connectorIds &&
    (indexingStatus ?? []).join(',') === expected.indexingStatus &&
    pagination.totalItems < expected.count
  );
}
